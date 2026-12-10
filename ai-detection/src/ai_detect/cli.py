"""CLI ai-detect.

  ai-detect check-url URL [--package-type T]     2.1 a (i)  : demande de nouveau proxy
  ai-detect scan --mode new|incremental|full     2.1 a (ii) + 2.1 b : dépôts existants/nouveaux
  ai-detect rules-check                          valide le référentiel

Par défaut tout est en SIMULATION : --apply pour écrire les propriétés / labels.
Codes de sortie de check-url : 0 pas d'IA, 10 IA détectée (validation gouvernance),
20 revue requise. scan : 3 si --fail-on-new-ai et un nouveau dépôt contient de l'IA.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import __version__
from .classify import classify_url
from .rules import Rules, RulesError


def _log(msg: str) -> None:
    print(f"\033[1;34m[ai-detect]\033[0m {msg}", file=sys.stderr)


def cmd_check_url(a) -> int:
    rules = Rules.load(a.rules)
    verdicts = [classify_url(u, rules, a.package_type) for u in a.url]
    payload = [v.to_dict() for v in verdicts]
    print(json.dumps(payload if len(payload) > 1 else payload[0], indent=2, ensure_ascii=False))
    return max(v.exit_code for v in verdicts)


def cmd_rules_check(a) -> int:
    try:
        r = Rules.load(a.rules)
    except (RulesError, OSError) as exc:
        print(f"Référentiel invalide : {exc}", file=sys.stderr)
        return 1
    n_pkg = sum(len(x.names) + len(x.patterns) for rs in r.packages.values() for x in rs)
    _log(f"OK : {len(r.urls)} règles URL, {n_pkg} noms/motifs de paquets, "
         f"{len(r.model_strong) + len(r.model_weak)} règles de fichiers modèles")
    return 0


def _ensure_xray_index(client, results, apply: bool) -> list[str]:
    """Ajoute à l'indexation Xray les dépôts locaux nouveaux non indexés."""
    cfg = client.xray_indexed_repos()
    indexed = {r.get("name") for r in cfg.get("indexed_repos", [])}
    todo = [r.key for r in results if r.rclass in ("local", "federated")
            and r.status in ("new", "changed") and r.key not in indexed]
    if todo and apply:
        moving = [r for r in cfg.get("non_indexed_repos", []) if r.get("name") in todo]
        cfg["indexed_repos"] = cfg.get("indexed_repos", []) + moving
        cfg["non_indexed_repos"] = [r for r in cfg.get("non_indexed_repos", []) if r.get("name") not in todo]
        client.xray_set_indexed_repos(cfg)
    return todo


def cmd_scan(a) -> int:
    from .jfrog import JFrogClient
    from .labeler import Labeler, write_reports
    from .scanner import Scanner, State

    rules = Rules.load(a.rules)
    client = JFrogClient.from_env()

    if a.state_artifactory:
        repo, _, path = a.state_artifactory.partition("/")
        state = State.from_bytes(client.get_file(repo, path))
    else:
        state = State.load(a.state)

    scanner = Scanner(
        client, rules, state,
        mode=a.mode, scope=a.scope,
        repos=[r for r in (a.repos or "").split(",") if r],
        max_items=a.max_items, max_xray=a.max_xray,
        use_xray=not a.no_xray, scan_archives=not a.no_archives,
    )
    _log(f"Scan {a.mode} / {a.scope} ({'ÉCRITURE' if a.apply else 'simulation'})")
    results = scanner.run()

    iq = None
    if a.iq:
        from .iq import IqClient
        iq = IqClient.from_env()
    actions = Labeler(client, apply=a.apply, iq=iq, max_writes=a.max_writes).label(results)

    if a.ensure_xray_index:
        todo = _ensure_xray_index(client, results, a.apply)
        if todo:
            _log(("Indexation Xray activée pour : " if a.apply else "À indexer dans Xray : ") + ", ".join(todo))

    doc = write_reports(a.out, results, actions, {"mode": a.mode, "scope": a.scope, "apply": a.apply})

    if a.apply or a.save_state_in_dry_run:
        for r in results:
            if r.scan_mode != "skipped" and not r.errors:
                state.record({"key": r.key, "rclass": r.rclass, "package_type": r.package_type,
                              "url": r.url}, scanner.started, r.summary(),
                             merge=r.scan_mode == "incremental")
        if a.state_artifactory:
            repo, _, path = a.state_artifactory.partition("/")
            client.put_file(repo, path, json.dumps(state.data, indent=2, sort_keys=True).encode())
        elif a.state:
            state.save(a.state)

    if a.publish:
        repo, _, prefix = a.publish.partition("/")
        stamp = scanner.started[:19].replace(":", "")
        for name, ctype in (("ai-inventory.json", "application/json"), ("ai-findings.csv", "text/csv"),
                            ("ai-summary.md", "text/markdown")):
            data = (Path(a.out) / name).read_bytes()
            for target in (f"{prefix.strip('/')}/{stamp}/{name}", f"{prefix.strip('/')}/latest/{name}"):
                client.put_file(repo, target.strip("/"), data, ctype)
        _log(f"Rapports publiés dans {repo}/{prefix.strip('/')}/{stamp}/")

    _log(f"{len(results)} dépôts, {sum(len(r.findings) for r in results)} signaux, "
         f"{doc['actions']['planned']} actions ({doc['actions']['done']} faites, "
         f"{len(doc['actions']['errors'])} en erreur). Rapports : {a.out}/")
    if doc["new_repos_with_ai"]:
        _log("Nouveaux dépôts avec de l'IA : " + ", ".join(doc["new_repos_with_ai"]))
        if a.fail_on_new_ai:
            return 3
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="ai-detect", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=__version__)
    ap.add_argument("--rules", help="référentiel YAML (défaut : rules/ai-rules.yaml)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("check-url", help="classer une ou plusieurs URL de proxy")
    p.add_argument("url", nargs="+")
    p.add_argument("--package-type", help="type du dépôt remote demandé (pypi, huggingfaceml…)")
    p.set_defaults(func=cmd_check_url)

    p = sub.add_parser("rules-check", help="valider le référentiel")
    p.set_defaults(func=cmd_rules_check)

    p = sub.add_parser("scan", help="scanner les dépôts Artifactory")
    p.add_argument("--mode", choices=["new", "incremental", "full"], default="incremental")
    p.add_argument("--scope", choices=["remote", "local", "all"], default="all")
    p.add_argument("--repos", help="liste de clés séparées par des virgules")
    p.add_argument("--apply", action="store_true", help="écrire propriétés et labels")
    p.add_argument("--iq", action="store_true", help="pousser les labels vers Nexus IQ")
    p.add_argument("--ensure-xray-index", action="store_true",
                   help="indexer dans Xray les nouveaux dépôts locaux")
    p.add_argument("--state", default="ai-detect-state.json")
    p.add_argument("--state-artifactory", help="état stocké dans Artifactory : repo/chemin.json")
    p.add_argument("--save-state-in-dry-run", action="store_true")
    p.add_argument("--out", default="ai-report")
    p.add_argument("--publish", help="publier les rapports dans Artifactory : repo/prefixe")
    p.add_argument("--max-items", type=int, help="fichiers max par dépôt")
    p.add_argument("--max-xray", type=int, default=500, help="artefacts max envoyés à Xray par dépôt")
    p.add_argument("--max-writes", type=int, default=20000)
    p.add_argument("--no-xray", action="store_true")
    p.add_argument("--no-archives", action="store_true")
    p.add_argument("--fail-on-new-ai", action="store_true")
    p.set_defaults(func=cmd_scan)

    a = ap.parse_args(argv)
    return a.func(a)


if __name__ == "__main__":
    sys.exit(main())

"""Labeling (exigence 2.2) : propriétés Artifactory, Nexus IQ, rapports.

Propriétés posées sur chaque artefact concerné (interrogeables en AQL, utilisables
dans les filtres de watches Xray et dans les permissions) :

  ai.detected    true
  ai.label       ai-genai-model, ai-traditional-capability, ... (multi-valeur)
  ai.type        genai | traditional | mixed | undetermined   (fusion des signaux)
  ai.asset       pretrained-model | dev-capability            (multi-valeur)
  ai.access      artifact | dependency | ...                  (multi-valeur)
  ai.subtype     llm, llm-sdk, agent-framework, classical-ml… (multi-valeur)
  ai.confidence  high | medium | low
  ai.review      required | no
  ai.rule        identifiants des règles déclenchées
  ai.components  composants IA embarqués (dépendances), 10 max
  ai.detect.version / ai.detect.date

Sur la racine du dépôt (ou de son cache pour un remote) : ai.repo.* = synthèse.
"""
from __future__ import annotations

import csv
import io
import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import __version__
from .scanner import RepoResult, now_iso
from .taxonomy import Finding, summarize

MANAGED_KEYS = ["ai.detected", "ai.label", "ai.type", "ai.asset", "ai.access", "ai.subtype",
                "ai.confidence", "ai.review", "ai.rule", "ai.components",
                "ai.detect.version", "ai.detect.date"]
COMPARED_KEYS = [k for k in MANAGED_KEYS if k not in ("ai.detect.date", "ai.detect.version")]


def artifact_props(findings: list[Finding]) -> dict[str, str]:
    s = summarize(findings)
    props = {
        "ai.detected": "true",
        "ai.label": ",".join(s["labels"]),
        "ai.type": s["type"],
        "ai.asset": ",".join(s["assets"]),
        "ai.access": ",".join(s["access"]),
        "ai.subtype": ",".join(s["subtypes"]),
        "ai.confidence": s["confidence"],
        "ai.review": "required" if s["review"] else "no",
        "ai.rule": ",".join(s["rules"]),
    }
    comps = [c.split("://", 1)[-1] for c in s["components"]]
    if comps:
        props["ai.components"] = ",".join(comps[:10])
    return props


def repo_props(res: RepoResult) -> dict[str, str]:
    """Synthèse du dépôt. En incrémental, fusionnée avec les labels déjà connus."""
    s = res.summary()
    labels = sorted(set(s.get("labels", [])) | set(res.previous_labels))
    if not labels:
        status = "no-ai"
    elif labels == ["ai-review"]:
        status = "review"
    else:
        status = "ai-detected"
    props = {
        "ai.repo.status": status,
        "ai.repo.labels": ",".join(labels) or "none",
        "ai.repo.type": s.get("type", "none") if s.get("detected") else "none",
        "ai.repo.assets": ",".join(s.get("assets", [])) or "none",
        "ai.repo.artifacts": str(s.get("artifacts_with_ai", 0)),
    }
    if res.endpoint:
        props["ai.repo.endpoint"] = res.endpoint.status
        props["ai.repo.endpoint.labels"] = ",".join(s.get("endpoint_labels", [])) or "none"
    return props


@dataclass
class Action:
    kind: str  # set-props | delete-props | iq-assign | iq-labels
    repo: str
    path: str
    detail: dict = field(default_factory=dict)
    done: bool = False
    error: str = ""


class Labeler:
    def __init__(self, platform, *, apply: bool = False, iq=None, max_writes: int = 20000):
        self.p = platform
        self.apply = apply
        self.iq = iq
        self.max_writes = max_writes
        self.actions: list[Action] = []
        self.date = now_iso()

    def _do(self, action: Action, fn) -> None:
        self.actions.append(action)
        if not self.apply:
            return
        writes = sum(1 for a in self.actions if a.done)
        if writes >= self.max_writes:
            action.error = "max-writes atteint"
            return
        try:
            fn()
            action.done = True
        except Exception as exc:  # noqa: BLE001 - on continue, l'erreur est rapportée
            action.error = str(exc)[:300]

    def label(self, results: list[RepoResult]) -> list[Action]:
        if self.iq and self.apply:
            act = Action("iq-labels", "", "")
            self._do(act, lambda: act.detail.update(created=self.iq.ensure_labels()))

        stamp = {"ai.detect.version": __version__, "ai.detect.date": self.date}
        for res in results:
            # --- artefacts ----------------------------------------------------------
            by_path: dict[str, list[Finding]] = defaultdict(list)
            for f in res.findings:
                if f.path:
                    by_path[f.path].append(f)
            for path, fs in sorted(by_path.items()):
                props = artifact_props(fs)
                current = res.items_props.get(path, {})
                stale_keys = [k for k in COMPARED_KEYS if k in current and k not in props]
                if all(current.get(k) == v for k, v in props.items()) and not stale_keys:
                    continue  # déjà à jour : aucune écriture
                full = {**props, **stamp}
                self._do(Action("set-props", res.storage_key, path, full),
                         lambda r=res.storage_key, p=path, v=full: self.p.set_props(r, p, v))
                if stale_keys:
                    self._do(Action("delete-props", res.storage_key, path, {"keys": stale_keys}),
                             lambda r=res.storage_key, p=path, k=stale_keys: self.p.delete_props(r, p, k))
                if self.iq:
                    sha1 = next((f.sha1 for f in fs if f.sha1), "")
                    for label in sorted({f.label for f in fs}) if sha1 else []:
                        self._do(Action("iq-assign", res.storage_key, path, {"sha1": sha1, "label": label}),
                                 lambda s=sha1, l=label: self.iq.assign(s, l))

            # --- labels devenus obsolètes (règle retirée, faux positif corrigé) -------
            for path in res.stale:
                self._do(Action("delete-props", res.storage_key, path, {"keys": MANAGED_KEYS}),
                         lambda r=res.storage_key, p=path: self.p.delete_props(r, p, MANAGED_KEYS))

            # --- synthèse au niveau du dépôt -----------------------------------------
            # en incrémental sans nouveauté, la synthèse existante reste valable
            incremental_noop = res.scan_mode == "incremental" and not res.findings
            if res.scan_mode != "skipped" and not res.errors and not incremental_noop:
                props = {**repo_props(res), **stamp}
                self._do(Action("set-props", res.storage_key, "", props),
                         lambda r=res.storage_key, v=props: self.p.set_props(r, "", v))
        return self.actions


# =============================================================================
# Rapports
# =============================================================================


def write_reports(out: str | Path, results: list[RepoResult], actions: list[Action], meta: dict) -> dict:
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    new_ai = [r.key for r in results if r.status in ("new", "changed") and r.summary().get("detected")]
    doc = {
        **meta,
        "tool_version": __version__,
        "generated_at": now_iso(),
        "new_repos_with_ai": new_ai,
        "repos": [r.to_dict() for r in results],
        "actions": {
            "planned": len(actions),
            "done": sum(a.done for a in actions),
            "errors": [a.__dict__ for a in actions if a.error][:200],
        },
    }
    (out / "ai-inventory.json").write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")

    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["repo", "repo_class", "target_kind", "target", "label", "ai_type", "asset", "access",
                "subtype", "confidence", "needs_review", "rule", "evidence", "component", "sha1"])
    for r in results:
        for f in r.endpoint_findings + r.findings:
            w.writerow([r.key, r.rclass, f.target_kind, f.target, f.label, f.ai_type.value, f.asset.value,
                        f.access.value, f.subtype, f.confidence, f.needs_review, f.rule, f.evidence,
                        f.component, f.sha1])
    (out / "ai-findings.csv").write_text(buf.getvalue(), encoding="utf-8")

    lines = [
        f"# Inventaire IA — {doc['generated_at']}",
        "",
        f"Mode `{meta.get('mode')}`, périmètre `{meta.get('scope')}`, "
        f"{'écriture' if meta.get('apply') else 'SIMULATION (aucune écriture)'}.",
        "",
    ]
    if new_ai:
        lines += ["**Nouveaux dépôts avec de l'IA (à valider par la gouvernance) :** "
                  + ", ".join(f"`{k}`" for k in new_ai), ""]
    lines += ["| Dépôt | Classe | Statut | URL / point d'accès | Labels | Artefacts IA | Revue |",
              "|---|---|---|---|---|---|---|"]
    for r in results:
        s = r.summary()
        labels = ", ".join(s.get("labels", [])) or "—"
        lines.append(
            f"| `{r.key}` | {r.rclass} | {r.status} / {r.scan_mode} | {r.url or '—'} "
            f"| {labels} | {s.get('artifacts_with_ai', 0)} | {'oui' if s.get('review') else ''} |"
        )
    errs = [(r.key, e) for r in results for e in r.errors]
    if errs:
        lines += ["", "## Erreurs / limites", ""] + [f"- `{k}` : {e}" for k, e in errs]
    (out / "ai-summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return doc

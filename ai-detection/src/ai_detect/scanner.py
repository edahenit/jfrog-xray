"""Orchestration : quels dépôts scanner, comment, et ce qu'on y trouve.

  remote  (2.1 a) : classification de l'URL + du type de dépôt, puis scan du cache
                    (ce que les utilisateurs ont réellement tiré par ce proxy)
  local   (2.1 b) : paquets IA stockés, modèles (fichiers + archives), dépendances
                    transitives via Xray

« Nouveau » = absent de l'état, ou URL/type modifié depuis le dernier scan (un proxy
existant dont on change l'URL est réévalué comme une nouvelle demande).
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Protocol

from .classify import (
    UrlVerdict,
    classify_component,
    classify_url,
    coordinates,
    detect_models,
    parse_component_id,
    _hint_type,
)
from .rules import Rules
from .taxonomy import Access, AiType, Asset, Finding, summarize


class Platform(Protocol):
    def list_repos(self) -> list[dict]: ...
    def storage_repo(self, repo: dict) -> str: ...
    def items(self, repo_key: str, modified_after: str | None = None, max_items: int | None = None): ...
    def archive_entries(self, repo_key: str, patterns: list[str]) -> list[dict]: ...
    def fetch_small(self, repo: str, path: str, name: str) -> bytes | None: ...
    def dependency_components(self, repo: str, path: str, name: str) -> list[str]: ...


# Artefacts « principaux » qu'Xray sait décomposer en composants
XRAY_CANDIDATES = {
    "pypi": ["*.whl", "*.tar.gz"],
    "npm": ["*.tgz"],
    "maven": ["*.jar", "*.war", "*.ear"],
    "gradle": ["*.jar", "*.war", "*.ear"],
    "docker": ["manifest.json"],
    "oci": ["manifest.json"],
    "nuget": ["*.nupkg"],
    "go": ["*.zip"],
    "conda": ["*.conda", "*.tar.bz2"],
    "generic": ["*.zip", "*.tar.gz", "*.tgz", "*.jar", "*.whl"],
}
XRAY_SKIP = ["*-sources.jar", "*-javadoc.jar", "*-tests.jar"]
ARCHIVE_MODEL_PATTERNS = ["*.gguf", "*.safetensors", "*.onnx", "*.pt", "*.pth", "*.tflite",
                          "*.keras", "*.mlmodel", "saved_model.pb", "pytorch_model*.bin"]


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def fingerprint(repo: dict) -> str:
    raw = f"{repo['rclass']}|{repo['package_type']}|{repo.get('url', '').rstrip('/').lower()}"
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


# =============================================================================
# État (dépôts déjà évalués)
# =============================================================================


class State:
    def __init__(self, data: dict | None = None):
        self.data = data or {"version": 1, "repos": {}}

    @classmethod
    def load(cls, path: str | Path | None) -> "State":
        if path and Path(path).is_file():
            return cls(json.loads(Path(path).read_text(encoding="utf-8")))
        return cls()

    @classmethod
    def from_bytes(cls, raw: bytes | None) -> "State":
        return cls(json.loads(raw)) if raw else cls()

    def save(self, path: str | Path) -> None:
        Path(path).write_text(json.dumps(self.data, indent=2, sort_keys=True), encoding="utf-8")

    def status(self, repo: dict) -> str:
        prev = self.data["repos"].get(repo["key"])
        if not prev:
            return "new"
        return "changed" if prev.get("fingerprint") != fingerprint(repo) else "existing"

    def last_scan(self, key: str) -> str | None:
        return (self.data["repos"].get(key) or {}).get("last_scan")

    def labels(self, key: str) -> list[str]:
        return list((self.data["repos"].get(key) or {}).get("labels", []))

    def record(self, repo: dict, started: str, summary: dict, *, merge: bool = False) -> None:
        labels = set(summary.get("labels", []))
        if merge:  # passage incrémental : on garde ce qui avait déjà été trouvé
            labels |= set(self.labels(repo["key"]))
        self.data["repos"][repo["key"]] = {
            "fingerprint": fingerprint(repo),
            "rclass": repo["rclass"],
            "package_type": repo["package_type"],
            "url": repo.get("url", ""),
            "last_scan": started,
            "labels": sorted(labels),
        }


# =============================================================================
# Résultats
# =============================================================================


@dataclass
class RepoResult:
    key: str
    rclass: str
    package_type: str
    url: str
    storage_key: str
    status: str  # new | changed | existing
    scan_mode: str  # full | incremental | skipped
    endpoint: UrlVerdict | None = None
    findings: list[Finding] = field(default_factory=list)
    items_scanned: int = 0
    items_props: dict[str, dict] = field(default_factory=dict)  # path -> propriétés existantes
    stale: list[str] = field(default_factory=list)  # artefacts labellisés qui ne le sont plus
    errors: list[str] = field(default_factory=list)
    previous_labels: list[str] = field(default_factory=list)  # état avant un passage incrémental

    @property
    def endpoint_findings(self) -> list[Finding]:
        return self.endpoint.findings if self.endpoint else []

    def summary(self) -> dict:
        allf = self.endpoint_findings + self.findings
        s = summarize(allf)
        s["artifacts_with_ai"] = len({f.path for f in self.findings if f.path})
        if self.endpoint:
            s["endpoint_status"] = self.endpoint.status
            s["endpoint_labels"] = sorted({f.label for f in self.endpoint.findings})
        return s

    def to_dict(self) -> dict:
        return {
            "key": self.key,
            "rclass": self.rclass,
            "package_type": self.package_type,
            "url": self.url,
            "status": self.status,
            "scan_mode": self.scan_mode,
            "items_scanned": self.items_scanned,
            "summary": self.summary(),
            "endpoint": self.endpoint.to_dict() if self.endpoint else None,
            "findings": [f.to_dict() for f in self.findings],
            "stale_labels": self.stale,
            "errors": self.errors,
        }


# =============================================================================
# Scanner
# =============================================================================


class Scanner:
    def __init__(
        self,
        platform: Platform,
        rules: Rules,
        state: State,
        *,
        mode: str = "incremental",  # new | incremental | full
        scope: str = "all",  # remote | local | all
        repos: list[str] | None = None,
        max_items: int | None = None,
        max_xray: int = 500,
        use_xray: bool = True,
        scan_archives: bool = True,
        fetch_metadata: bool = True,
    ):
        self.p = platform
        self.rules = rules
        self.state = state
        self.mode = mode
        self.scope = scope
        self.only = set(repos or [])
        self.max_items = max_items
        self.max_xray = max_xray
        self.use_xray = use_xray
        self.scan_archives = scan_archives
        self.fetch = self.p.fetch_small if fetch_metadata else None
        self.started = now_iso()

    def _in_scope(self, repo: dict) -> bool:
        if self.only and repo["key"] not in self.only:
            return False
        rc = repo["rclass"]
        if rc == "virtual":
            return False  # agrège des dépôts déjà couverts
        if self.scope == "remote":
            return rc == "remote"
        if self.scope == "local":
            return rc in ("local", "federated")
        return rc in ("remote", "local", "federated")

    def run(self) -> list[RepoResult]:
        results = []
        for repo in sorted(self.p.list_repos(), key=lambda r: r["key"]):
            if not self._in_scope(repo):
                continue
            results.append(self.scan_repo(repo))
        return results

    def scan_repo(self, repo: dict) -> RepoResult:
        status = self.state.status(repo)
        if self.mode == "full" or status in ("new", "changed"):
            scan_mode, since = "full", None
        elif self.mode == "incremental":
            scan_mode, since = "incremental", self.state.last_scan(repo["key"])
        else:
            scan_mode, since = "skipped", None

        res = RepoResult(
            key=repo["key"],
            rclass=repo["rclass"],
            package_type=repo["package_type"],
            url=repo.get("url", ""),
            storage_key=self.p.storage_repo(repo),
            status=status,
            scan_mode=scan_mode,
            previous_labels=self.state.labels(repo["key"]) if scan_mode == "incremental" else [],
        )

        # --- 2.1 a) le point d'accès lui-même --------------------------------------
        if repo["rclass"] == "remote":
            res.endpoint = classify_url(repo.get("url", ""), self.rules, repo["package_type"])
        elif repo["package_type"] in self.rules.package_types:
            r = self.rules.package_types[repo["package_type"]]
            f = Finding(target=repo["key"], target_kind="repository", ai_type=r.ai_type,
                        asset=r.asset, access=Access.ARTIFACT, subtype=r.subtype,
                        confidence=r.confidence, rule=r.id,
                        evidence=f"dépôt de type {repo['package_type']}", repo=repo["key"])
            res.endpoint = UrlVerdict(repo["key"], "ai", [f], "Dépôt de modèles")

        if scan_mode == "skipped":
            return res

        # --- contenu ------------------------------------------------------------------
        try:
            items = list(self.p.items(res.storage_key, modified_after=since, max_items=self.max_items))
        except Exception as exc:  # noqa: BLE001 - un dépôt en erreur ne bloque pas les autres
            res.errors.append(f"inventaire : {exc}")
            return res
        res.items_scanned = len(items)
        res.items_props = {self._rel(i): i.get("properties", {}) for i in items}
        res.findings = self.scan_content(repo, res.storage_key, items, res.errors)

        if scan_mode == "full":
            found = {f.path for f in res.findings if f.path}
            res.stale = sorted(
                p for p, props in res.items_props.items()
                if props.get("ai.detected") and p not in found
            )
        return res

    @staticmethod
    def _rel(item: dict) -> str:
        return "/".join(p for p in (item.get("path", "").strip("/"), item["name"]) if p)

    def scan_content(self, repo: dict, storage_key: str, items: list[dict], errors: list[str]) -> list[Finding]:
        pt = repo["package_type"]
        is_local = repo["rclass"] in ("local", "federated")
        findings: list[Finding] = []

        # 1. Paquets IA stockés tels quels (wheel langchain, image ollama, jar langchain4j…)
        for it in items:
            coord = coordinates(pt, it)
            if not coord:
                continue
            f = classify_component(coord[0], coord[1], self.rules, access=Access.ARTIFACT,
                                   target=f"{storage_key}/{self._rel(it)}", repo=storage_key,
                                   path=self._rel(it), sha1=it.get("sha1", ""))
            if f:
                findings.append(f)

        # 2. Modèles pré-entraînés (fichiers de poids + métadonnées du dossier)
        findings += detect_models(
            storage_key, items, self.rules, self.fetch,
            whole_repo_is_model=pt in self.rules.package_types,
        )

        if not is_local:
            return findings

        # 3. Modèles cachés dans des archives (zip, tar, jar) indexées par Artifactory
        if self.scan_archives:
            try:
                for arc in self.p.archive_entries(storage_key, ARCHIVE_MODEL_PATTERNS):
                    rel = self._rel(arc)
                    hint = _hint_type(" ".join(arc["entries"]) + " " + rel, self.rules)
                    gguf = any(e.lower().endswith((".gguf", ".llamafile")) for e in arc["entries"])
                    ai_type = AiType.GENAI if gguf else (hint or AiType.UNDETERMINED)
                    findings.append(Finding(
                        target=f"{storage_key}/{rel}", target_kind="artifact", ai_type=ai_type,
                        asset=Asset.MODEL, access=Access.ARTIFACT, subtype="embedded-model",
                        confidence="high" if gguf or hint else "medium", rule="model.archive-entry",
                        evidence="archive contient " + ",".join(arc["entries"][:5]),
                        repo=storage_key, path=rel, sha1=arc.get("sha1", ""),
                    ))
            except Exception as exc:  # noqa: BLE001
                errors.append(f"archives : {exc}")

        # 4. Dépendances transitives (Xray) des livrables
        if self.use_xray:
            patterns = XRAY_CANDIDATES.get(pt, [])
            cands = [i for i in items
                     if any(fnmatchcase(i["name"].lower(), p) for p in patterns)
                     and not any(fnmatchcase(i["name"].lower(), s) for s in XRAY_SKIP)]
            if len(cands) > self.max_xray:
                errors.append(f"xray : {len(cands)} candidats, limité à {self.max_xray} "
                              "(les suivants au prochain passage incrémental)")
                cands = cands[: self.max_xray]
            for it in cands:
                rel = self._rel(it)
                seen = set()
                for cid in self.p.dependency_components(storage_key, it.get("path", ""), it["name"]):
                    parsed = parse_component_id(cid)
                    if not parsed:
                        continue
                    eco, name, version = parsed
                    f = classify_component(eco, name, self.rules, version=version,
                                           access=Access.DEPENDENCY,
                                           target=f"{storage_key}/{rel}", repo=storage_key,
                                           path=rel, sha1=it.get("sha1", ""))
                    if f and f.component not in seen:
                        seen.add(f.component)
                        f.evidence = f"dépendance {cid}"
                        findings.append(f)
        return _dedupe(findings)


def _dedupe(findings: list[Finding]) -> list[Finding]:
    out, seen = [], set()
    for f in findings:
        k = (f.path, f.rule, f.component, f.ai_type, f.asset, f.access)
        if k not in seen:
            seen.add(k)
            out.append(f)
    return out

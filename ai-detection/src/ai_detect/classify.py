"""Classifieurs : URL (2.1 a), composants/paquets et fichiers de modèles (2.1 b)."""
from __future__ import annotations

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Callable, Iterable
from urllib.parse import urlsplit

import yaml

from .rules import Rule, Rules, normalize_name
from .taxonomy import Access, AiType, Asset, Finding

# =============================================================================
# 2.1 a) URL
# =============================================================================


@dataclass
class UrlVerdict:
    url: str
    status: str  # ai | review | not-ai
    findings: list[Finding] = field(default_factory=list)
    note: str = ""

    @property
    def exit_code(self) -> int:
        return {"not-ai": 0, "ai": 10, "review": 20}[self.status]

    def to_dict(self) -> dict:
        return {
            "url": self.url,
            "status": self.status,
            "note": self.note,
            "labels": sorted({f.label for f in self.findings}),
            "findings": [f.to_dict() for f in self.findings],
        }


def _finding_from_rule(rule: Rule, target: str, kind: str, evidence: str, **kw) -> Finding:
    return Finding(
        target=target,
        target_kind=kind,
        ai_type=rule.ai_type,
        asset=rule.asset,
        access=rule.access,
        subtype=rule.subtype,
        confidence=rule.confidence,
        rule=rule.id,
        evidence=evidence,
        **kw,
    )


def _path_ok(rule: Rule, path: str) -> bool:
    return not rule.paths or any(path.startswith(p) for p in rule.paths)


def classify_url(url: str, rules: Rules, package_type: str | None = None) -> UrlVerdict:
    """Classe une URL de proxy (demandée ou existante).

    Ordre : type de dépôt intrinsèquement IA > hôte exact > hôte générique >
    registre neutre > mots-clés (revue).
    """
    raw = url.strip()
    parts = urlsplit(raw if "://" in raw else f"https://{raw}")
    host = (parts.hostname or "").lower()
    path = (parts.path or "/").lower()
    findings: list[Finding] = []

    if package_type and package_type.lower() in rules.package_types:
        r = rules.package_types[package_type.lower()]
        findings.append(_finding_from_rule(r, raw, "endpoint", f"type de dépôt {package_type}"))

    exact = [r for r in rules.urls if host in r.hosts and _path_ok(r, path)]
    glob = [r for r in rules.urls if Rules.host_matches(host, r.hosts) and _path_ok(r, path)]
    for r in (exact or glob)[:1]:
        findings.append(_finding_from_rule(r, raw, "endpoint", f"hôte {host}{path if r.paths else ''}"))

    if findings:
        status = "review" if all(f.needs_review for f in findings) else "ai"
        return UrlVerdict(raw, status, findings, "Accès direct à des modèles ou capacités d'IA")

    if Rules.host_matches(host, rules.neutral_hosts):
        return UrlVerdict(
            raw,
            "not-ai",
            note="Registre généraliste : l'URL n'est pas de l'IA, mais le contenu proxifié "
            "peut l'être (couvert par le scan du cache et par Firewall/Curation).",
        )

    tokens = set(re.split(r"[^a-z0-9]+", f"{host} {path}")) - {""}
    hits = sorted(tokens & rules.url_keywords)
    if hits:
        f = Finding(
            target=raw,
            target_kind="endpoint",
            ai_type=AiType.UNDETERMINED,
            asset=Asset.UNDETERMINED,
            access=Access.UNKNOWN,
            subtype="unknown",
            confidence="low",
            rule="url.keyword-heuristic",
            evidence="mots-clés : " + ",".join(hits),
        )
        return UrlVerdict(raw, "review", [f], "URL inconnue avec des mots-clés IA : revue requise")
    return UrlVerdict(raw, "not-ai", note="Aucun signal IA connu")


# =============================================================================
# 2.1 b) Composants (paquets directs et dépendances transitives Xray)
# =============================================================================

XRAY_SCHEMES = {
    "pypi": "pypi",
    "npm": "npm",
    "gav": "maven",
    "maven": "maven",
    "go": "go",
    "nuget": "nuget",
    "docker": "docker",
    "conda": "conda",
}


def parse_component_id(cid: str) -> tuple[str, str, str] | None:
    """'pypi://langchain:0.3.1' -> ('pypi', 'langchain', '0.3.1')."""
    if "://" not in cid:
        return None
    scheme, rest = cid.split("://", 1)
    eco = XRAY_SCHEMES.get(scheme.lower())
    if not eco:
        return None
    if ":" in rest:
        name, version = rest.rsplit(":", 1)
    else:
        name, version = rest, ""
    return eco, name, version


def classify_component(
    ecosystem: str,
    name: str,
    rules: Rules,
    *,
    version: str = "",
    access: Access = Access.ARTIFACT,
    **kw,
) -> Finding | None:
    r = rules.match_package(ecosystem, name)
    if not r:
        return None
    eco = rules.ecosystem(ecosystem)
    cid = f"{eco}://{normalize_name(eco, name)}" + (f":{version}" if version else "")
    kw.setdefault("target", cid)
    return Finding(
        target_kind="component",
        ai_type=r.ai_type,
        asset=r.asset,
        access=access,
        subtype=r.subtype,
        confidence=r.confidence,
        rule=r.id,
        evidence=f"paquet {name}",
        component=cid,
        **kw,
    )


_WHEEL = re.compile(r"^(?P<n>.+?)-\d[^-]*(-\d[^-]*)?-[^-]+-[^-]+-[^-]+\.whl$", re.I)
_SDIST = re.compile(r"^(?P<n>.+?)-v?\d[\w.!+]*\.(tar\.gz|zip|tar\.bz2)$", re.I)
_NUPKG = re.compile(r"^(?P<n>.+?)\.\d+(\.\d+)*([-.][\w.]+)?\.nupkg$", re.I)
_CONDA = re.compile(r"^(?P<n>.+)-[^-]+-[^-]+\.(conda|tar\.bz2)$", re.I)


def coordinates(pkg_type: str, item: dict) -> tuple[str, str] | None:
    """(écosystème, nom) d'un artefact stocké, depuis ses propriétés ou son chemin.

    item : {"path": "...", "name": "...", "properties": {k: v}}
    """
    pt = (pkg_type or "").lower()
    props = item.get("properties") or {}
    path, name = item.get("path", ""), item.get("name", "")
    if pt == "pypi":
        if props.get("pypi.name"):
            return "pypi", props["pypi.name"]
        m = _WHEEL.match(name) or _SDIST.match(name)
        return ("pypi", m.group("n")) if m else None
    if pt == "npm":
        if props.get("npm.name"):
            return "npm", props["npm.name"]
        full = f"{path}/{name}".strip("/")
        return ("npm", full.split("/-/")[0]) if "/-/" in full else None
    if pt in ("maven", "gradle", "ivy", "sbt"):
        segs = [s for s in path.split("/") if s and s != "."]
        if len(segs) >= 3 and name.endswith((".jar", ".pom", ".war", ".ear", ".aar")):
            return "maven", f"{'.'.join(segs[:-2])}:{segs[-2]}"
        return None
    if pt == "go":
        full = f"{path}/{name}"
        return ("go", full.split("/@v/")[0].strip("/")) if "/@v/" in full else None
    if pt == "nuget":
        if props.get("nuget.id"):
            return "nuget", props["nuget.id"]
        m = _NUPKG.match(name)
        return ("nuget", m.group("n")) if m else None
    if pt in ("docker", "oci"):
        # <image>/<tag>/manifest.json -> image
        if name == "manifest.json" and "/" in path.strip("/"):
            return "docker", path.strip("/").rsplit("/", 1)[0]
        return None
    if pt == "conda":
        m = _CONDA.match(name)
        return ("conda", m.group("n")) if m else None
    return None


# =============================================================================
# 2.1 b) Fichiers de modèles + métadonnées
# =============================================================================

Fetch = Callable[[str, str, str], "bytes | None"]  # (repo, path, name) -> contenu


def _match_any(name: str, patterns: Iterable[str]) -> bool:
    n = name.lower()
    return any(fnmatchcase(n, p.lower()) for p in patterns)


def _hint_type(text: str, rules: Rules) -> AiType | None:
    t = text.lower()
    genai = any(h in t for h in rules.name_hints.get("genai", []))
    trad = any(h in t for h in rules.name_hints.get("traditional", []))
    if genai and not trad:
        return AiType.GENAI
    if trad and not genai:
        return AiType.TRADITIONAL
    return None


def _parse_json(data: bytes | None) -> dict | None:
    if not data:
        return None
    try:
        v = json.loads(data.decode("utf-8", errors="replace"))
        return v if isinstance(v, dict) else None
    except (ValueError, UnicodeDecodeError):
        return None


def _front_matter(data: bytes | None) -> dict | None:
    if not data:
        return None
    text = data.decode("utf-8", errors="replace")
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.S)
    if not m:
        return None
    try:
        v = yaml.safe_load(m.group(1))
        return v if isinstance(v, dict) else None
    except yaml.YAMLError:
        return None


def metadata_type(files: dict[str, bytes | None], rules: Rules) -> tuple[AiType, str] | None:
    """Type d'un modèle d'après les fichiers de métadonnées du dossier."""
    m = rules.meta
    lower = {k.lower(): v for k, v in files.items()}
    for marker in m.get("genai_marker_files", []):
        if marker.lower() in lower:
            return AiType.GENAI, f"fichier {marker}"

    for fname in ("config.json", "model_index.json"):
        cfg = _parse_json(lower.get(fname))
        if not cfg:
            continue
        cls = str(cfg.get("_class_name", ""))
        if cls and cls in m.get("genai_diffusers_classes", []):
            return AiType.GENAI, f"{fname}: _class_name={cls}"
        archs = cfg.get("architectures") or []
        for a in archs if isinstance(archs, list) else []:
            if any(str(a).endswith(s) for s in m.get("genai_architecture_suffixes", [])):
                return AiType.GENAI, f"{fname}: architectures={a}"
            if any(str(a).endswith(s) for s in m.get("traditional_architecture_suffixes", [])):
                return AiType.TRADITIONAL, f"{fname}: architectures={a}"
        mt = str(cfg.get("model_type", "")).lower()
        if mt in m.get("genai_model_types", []):
            return AiType.GENAI, f"{fname}: model_type={mt}"
        if mt in m.get("traditional_model_types", []):
            return AiType.TRADITIONAL, f"{fname}: model_type={mt}"

    peft = _parse_json(lower.get("adapter_config.json"))
    if peft:
        task = str(peft.get("task_type", "")).upper()
        if task in m.get("genai_peft_tasks", []):
            return AiType.GENAI, f"adapter_config.json: task_type={task}"
        if task in m.get("traditional_peft_tasks", []):
            return AiType.TRADITIONAL, f"adapter_config.json: task_type={task}"

    card = _front_matter(lower.get("readme.md"))
    if card:
        tag = str(card.get("pipeline_tag", "")).lower()
        if tag in m.get("genai_pipeline_tags", []):
            return AiType.GENAI, f"README.md: pipeline_tag={tag}"
        if tag in m.get("traditional_pipeline_tags", []):
            return AiType.TRADITIONAL, f"README.md: pipeline_tag={tag}"

    mlmodel = lower.get("mlmodel")
    if mlmodel:
        try:
            flavors = (yaml.safe_load(mlmodel.decode("utf-8", errors="replace")) or {}).get("flavors", {})
        except (yaml.YAMLError, AttributeError):
            flavors = {}
        keys = set(flavors or {})
        if keys & set(m.get("genai_mlflow_flavors", [])):
            return AiType.GENAI, "MLmodel: flavors=" + ",".join(sorted(keys))
        if keys & set(m.get("traditional_mlflow_flavors", [])):
            return AiType.TRADITIONAL, "MLmodel: flavors=" + ",".join(sorted(keys))
    return None


METADATA_FILES = {
    "config.json",
    "generation_config.json",
    "model_index.json",
    "adapter_config.json",
    "readme.md",
    "mlmodel",
}


def _model_rule(name: str, rules: Rules) -> dict | None:
    for r in rules.model_strong:
        if _match_any(name, r["patterns"]):
            return r
    for r in rules.model_weak:
        if _match_any(name, r["patterns"]):
            return r
    return None


def detect_models(
    repo: str,
    items: list[dict],
    rules: Rules,
    fetch: Fetch | None = None,
    *,
    whole_repo_is_model: bool = False,
    access: Access = Access.ARTIFACT,
) -> list[Finding]:
    """Détecte les modèles pré-entraînés parmi des fichiers d'un dépôt.

    Les fichiers sont regroupés par dossier (= une « unité de modèle ») ; le type
    genai/traditional est déduit des métadonnées du dossier, puis des indices de nom,
    puis du format.
    """
    by_folder: dict[str, list[dict]] = defaultdict(list)
    for it in items:
        by_folder[it.get("path", "").strip("/")].append(it)

    findings: list[Finding] = []
    for folder, files in by_folder.items():
        names = {f["name"].lower(): f for f in files}
        has_meta = bool(METADATA_FILES & set(names)) and any(
            n in names for n in ("config.json", "generation_config.json", "model_index.json",
                                 "adapter_config.json", "mlmodel")
        )
        candidates = []
        for f in files:
            r = _model_rule(f["name"], rules)
            if not r:
                continue
            if r.get("requires_corroboration"):
                text = f"{folder}/{f['name']}".lower()
                if not (has_meta or any(k in text for k in rules.corroboration)):
                    continue
            candidates.append((f, r))
        if not candidates and whole_repo_is_model and files:
            candidates = [(f, {"ai_type": "undetermined", "subtype": "model-file", "confidence": "high"})
                          for f in files if f["name"].lower() not in METADATA_FILES]
        if not candidates:
            continue

        # Type du modèle : métadonnées > indices de nom > format
        meta_files: dict[str, bytes | None] = {}
        if fetch:
            for n, f in names.items():
                if n in METADATA_FILES and int(f.get("size") or 0) <= 2_000_000:
                    meta_files[f["name"]] = fetch(repo, folder, f["name"])
        else:
            meta_files = {f["name"]: None for n, f in names.items() if n in METADATA_FILES}
        meta = metadata_type(meta_files, rules)
        hint = _hint_type(folder + " " + " ".join(names), rules)

        for f, r in candidates:
            fmt_type = AiType(r.get("ai_type", "undetermined"))
            conf = r.get("confidence", "high")
            if meta:
                ai_type, why = meta
                conf = "high"
            elif fmt_type != AiType.UNDETERMINED:
                ai_type, why = fmt_type, f"format {f['name'].rsplit('.', 1)[-1]}"
            elif hint:
                ai_type, why = hint, "indice dans le nom"
                conf = "medium" if conf == "high" else conf
            else:
                ai_type, why = AiType.UNDETERMINED, "format de poids sans métadonnées"
            full = f"{folder}/{f['name']}".strip("/")
            findings.append(
                Finding(
                    target=f"{repo}/{full}",
                    target_kind="artifact",
                    ai_type=ai_type,
                    asset=Asset.MODEL,
                    access=access,
                    subtype=r.get("subtype", "model-weights"),
                    confidence=conf,
                    rule="model.file",
                    evidence=f"{f['name']} ; {why}",
                    repo=repo,
                    path=full,
                    sha1=f.get("sha1", ""),
                )
            )
    return findings

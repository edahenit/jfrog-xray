"""Chargement et validation du référentiel rules/ai-rules.yaml."""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from pathlib import Path

import yaml

from .taxonomy import CONFIDENCE, Access, AiType, Asset

DEFAULT_RULES = Path(__file__).resolve().parents[2] / "rules" / "ai-rules.yaml"


class RulesError(ValueError):
    pass


def normalize_name(ecosystem: str, name: str) -> str:
    """Normalise un nom de paquet pour la comparaison."""
    n = name.strip().lower()
    if ecosystem in ("pypi", "conda"):
        return re.sub(r"[-_.]+", "-", n)  # PEP 503
    if ecosystem == "docker":
        # retire le registre Docker Hub implicite et "library/"
        for prefix in ("docker.io/", "registry-1.docker.io/", "index.docker.io/"):
            if n.startswith(prefix):
                n = n[len(prefix):]
        if n.startswith("library/"):
            n = n[len("library/"):]
    return n


@dataclass
class Rule:
    id: str
    ai_type: AiType
    asset: Asset
    access: Access
    subtype: str
    confidence: str
    names: set[str] = field(default_factory=set)
    patterns: list[str] = field(default_factory=list)
    hosts: list[str] = field(default_factory=list)
    paths: list[str] = field(default_factory=list)


def _rule(raw: dict, ecosystem: str = "", default_access: str = "artifact") -> Rule:
    try:
        r = Rule(
            id=raw["id"],
            ai_type=AiType(raw["ai_type"]),
            asset=Asset(raw["asset"]),
            access=Access(raw.get("access", default_access)),
            subtype=raw.get("subtype", ""),
            confidence=raw.get("confidence", "high"),
            names={normalize_name(ecosystem, n) for n in raw.get("names", [])},
            patterns=[normalize_name(ecosystem, p) for p in raw.get("patterns", [])],
            hosts=[h.lower() for h in raw.get("hosts", [])],
            paths=[p.lower() for p in raw.get("paths", [])],
        )
    except (KeyError, ValueError) as exc:
        raise RulesError(f"Règle invalide {raw.get('id', raw)} : {exc}") from exc
    if r.confidence not in CONFIDENCE:
        raise RulesError(f"{r.id} : confidence inconnue {r.confidence}")
    return r


class Rules:
    def __init__(self, data: dict):
        self.raw = data
        self.urls = [_rule(u, default_access="hosted-api") for u in data.get("urls", [])]
        for u in self.urls:
            if not u.hosts:
                raise RulesError(f"{u.id} : 'hosts' obligatoire")
        self.neutral_hosts = [h.lower() for h in data.get("neutral_hosts", [])]
        self.url_keywords = {k.lower() for k in data.get("url_keywords", [])}
        self.package_types = {}
        for ptype, raw in (data.get("package_types") or {}).items():
            self.package_types[ptype.lower()] = _rule({"id": f"ptype.{ptype}", **raw})
        self.aliases = {k.lower(): v.lower() for k, v in (data.get("ecosystem_aliases") or {}).items()}
        self.packages: dict[str, list[Rule]] = {}
        for eco, rules in (data.get("packages") or {}).items():
            self.packages[eco] = [_rule(r, eco) for r in rules]
        mf = data.get("model_files") or {}
        self.model_strong = mf.get("strong", [])
        self.model_weak = mf.get("weak", [])
        self.corroboration = [k.lower() for k in mf.get("corroboration_keywords", [])]
        self.meta = data.get("model_metadata") or {}
        self.name_hints = data.get("model_name_hints") or {}
        self._check_ids()

    def _check_ids(self) -> None:
        ids = [r.id for r in self.urls] + [r.id for rs in self.packages.values() for r in rs]
        dupes = {i for i in ids if ids.count(i) > 1}
        if dupes:
            raise RulesError(f"Identifiants de règles en double : {sorted(dupes)}")

    @classmethod
    def load(cls, path: str | Path | None = None) -> "Rules":
        p = Path(path or os.environ.get("AI_DETECT_RULES") or DEFAULT_RULES)
        with open(p, encoding="utf-8") as fh:
            return cls(yaml.safe_load(fh))

    # --- correspondances ------------------------------------------------------
    def ecosystem(self, eco: str) -> str:
        eco = eco.lower()
        return self.aliases.get(eco, eco)

    def match_package(self, ecosystem: str, name: str) -> Rule | None:
        eco = self.ecosystem(ecosystem)
        n = normalize_name(eco, name)
        for r in self.packages.get(eco, []):
            if n in r.names:
                return r
        for r in self.packages.get(eco, []):
            if any(fnmatchcase(n, p) for p in r.patterns):
                return r
        return None

    @staticmethod
    def host_matches(host: str, patterns: list[str]) -> bool:
        return any(fnmatchcase(host, p) for p in patterns)

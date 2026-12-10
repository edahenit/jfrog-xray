"""Taxonomie des labels IA (exigence 2.2).

Deux axes obligatoires, un axe de contexte :

  ai.type   genai | traditional | mixed | undetermined
            genai        : le modèle/la brique GÉNÈRE du contenu (texte, image, son, code)
            traditional  : prédictif / discriminant (classification, régression, détection,
                           embeddings, ML classique)
            mixed        : brique qui sert aux deux (PyTorch, TensorFlow, hub Hugging Face…)
            undetermined : IA certaine, type non déterminable sans revue (ex. .safetensors nu)

  ai.asset  pretrained-model | dev-capability
            pretrained-model : poids déjà entraînés, ou accès à un modèle entraîné
                               (hub de modèles, API d'inférence hébergée)
            dev-capability   : de quoi CONSTRUIRE de l'IA (frameworks, SDK, orchestration,
                               runtimes d'inférence, bases vectorielles, MLOps)

  ai.access artifact | model-hub | hosted-api | package-source | dependency | unknown
            comment l'IA entre : binaire stocké, hub de modèles, API distante, source de
            paquets IA, dépendance transitive d'un livrable.

Le label composite (ai-<type>-<model|capability>) est la forme courte poussée vers les
outils de politique (Nexus IQ, Catalog JFrog) : 8 valeurs fixes + ai-review.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from enum import Enum


class AiType(str, Enum):
    GENAI = "genai"
    TRADITIONAL = "traditional"
    MIXED = "mixed"
    UNDETERMINED = "undetermined"


class Asset(str, Enum):
    MODEL = "pretrained-model"
    CAPABILITY = "dev-capability"
    UNDETERMINED = "undetermined"


class Access(str, Enum):
    ARTIFACT = "artifact"
    MODEL_HUB = "model-hub"
    HOSTED_API = "hosted-api"
    PACKAGE_SOURCE = "package-source"
    DEPENDENCY = "dependency"
    UNKNOWN = "unknown"


CONFIDENCE = {"low": 1, "medium": 2, "high": 3}

REVIEW_LABEL = "ai-review"
ALL_LABELS = [
    f"ai-{t.value}-{a}"
    for t in AiType
    for a in ("model", "capability")
] + [REVIEW_LABEL]

LABEL_DESCRIPTIONS = {
    "ai-genai-model": "Modele d'IA generative pre-entraine (ou acces a un tel modele)",
    "ai-genai-capability": "Brique de developpement d'IA generative (SDK LLM, orchestration, RAG)",
    "ai-traditional-model": "Modele d'IA traditionnelle pre-entraine (predictif, discriminant)",
    "ai-traditional-capability": "Brique de developpement d'IA traditionnelle (ML classique)",
    "ai-mixed-model": "Acces a des modeles generatifs et traditionnels (hub, plateforme)",
    "ai-mixed-capability": "Framework d'IA polyvalent (PyTorch, TensorFlow, ONNX Runtime...)",
    "ai-undetermined-model": "Modele pre-entraine dont le type reste a qualifier",
    "ai-undetermined-capability": "Brique d'IA dont le type reste a qualifier",
    REVIEW_LABEL: "Signal IA faible : revue humaine requise",
}


def composite_label(ai_type: AiType, asset: Asset) -> str:
    if asset == Asset.UNDETERMINED:
        return REVIEW_LABEL
    return f"ai-{ai_type.value}-{'model' if asset == Asset.MODEL else 'capability'}"


def merge_types(types) -> AiType:
    """Fusionne plusieurs types : genai + traditional -> mixed ; undetermined est neutre."""
    known = {AiType(t) for t in types} - {AiType.UNDETERMINED}
    if not known:
        return AiType.UNDETERMINED
    if len(known) == 1:
        return known.pop()
    return AiType.MIXED


def max_confidence(values) -> str:
    vals = [v for v in values if v in CONFIDENCE]
    return max(vals, key=CONFIDENCE.get) if vals else "low"


@dataclass
class Finding:
    """Un signal IA sur une cible (URL, artefact, dossier de modèle, composant)."""

    target: str
    target_kind: str  # url | endpoint | artifact | model-unit | component
    ai_type: AiType
    asset: Asset
    access: Access
    subtype: str
    confidence: str
    rule: str
    evidence: str
    repo: str = ""
    path: str = ""  # chemin complet dans le dépôt (dossier/fichier)
    sha1: str = ""
    component: str = ""  # identifiant du composant (ex. pypi://langchain:0.3.1)

    @property
    def label(self) -> str:
        return composite_label(self.ai_type, self.asset)

    @property
    def needs_review(self) -> bool:
        return (
            self.confidence == "low"
            or self.ai_type == AiType.UNDETERMINED
            or self.asset == Asset.UNDETERMINED
        )

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ai_type"] = self.ai_type.value
        d["asset"] = self.asset.value
        d["access"] = self.access.value
        d["label"] = self.label
        d["needs_review"] = self.needs_review
        return d


def summarize(findings: list[Finding]) -> dict:
    """Résumé agrégé (artefact ou dépôt) : sert aux propriétés et aux rapports."""
    if not findings:
        return {"detected": False}
    labels = sorted({f.label for f in findings})
    return {
        "detected": True,
        "labels": labels,
        "type": merge_types(f.ai_type for f in findings).value,
        "assets": sorted({f.asset.value for f in findings}),
        "access": sorted({f.access.value for f in findings}),
        "subtypes": sorted({f.subtype for f in findings if f.subtype}),
        "confidence": max_confidence(f.confidence for f in findings),
        # revue requise seulement si AUCUN signal fiable ne qualifie la cible
        "review": all(f.needs_review for f in findings),
        "rules": sorted({f.rule for f in findings}),
        "components": sorted({f.component for f in findings if f.component}),
        "count": len(findings),
    }

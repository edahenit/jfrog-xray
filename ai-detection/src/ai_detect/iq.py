"""Synchronisation des labels vers Sonatype Nexus IQ (Lifecycle / Repository Firewall).

APIs « Component Labels » v2 (documentées par Sonatype) :
  GET  /api/v2/labels/organization/{orgId}
  POST /api/v2/labels/organization/{orgId}        {"label","color","description"}
  POST /api/v2/components/{sha1}/labels/{label}/organizations/{orgId}

Les labels deviennent des conditions de politique IQ ("Label is ai-genai-model"),
donc visibles dans les rapports Lifecycle et utilisables par les politiques.
"""
from __future__ import annotations

import base64
import json
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

from .taxonomy import ALL_LABELS, LABEL_DESCRIPTIONS

COLORS = {
    "genai": "dark-purple",
    "traditional": "dark-blue",
    "mixed": "dark-green",
    "undetermined": "orange",
    "review": "dark-red",
}


class IqError(RuntimeError):
    pass


class IqClient:
    def __init__(self, url: str, user: str, password: str, org_id: str, timeout: int = 30):
        self.base = url.rstrip("/")
        self.auth = base64.b64encode(f"{user}:{password}".encode()).decode()
        self.org = org_id
        self.timeout = timeout
        ca = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE")
        self.ctx = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()

    @classmethod
    def from_env(cls) -> "IqClient":
        need = ["IQ_URL", "IQ_USER", "IQ_TOKEN", "IQ_ORG_ID"]
        missing = [v for v in need if not os.environ.get(v)]
        if missing:
            raise IqError("Variables manquantes : " + ", ".join(missing))
        return cls(os.environ["IQ_URL"], os.environ["IQ_USER"], os.environ["IQ_TOKEN"],
                   os.environ["IQ_ORG_ID"])

    def _req(self, method: str, path: str, body: dict | None = None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(f"{self.base}{path}", data=data, method=method)
        req.add_header("Authorization", f"Basic {self.auth}")
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as r:
                raw = r.read()
                return json.loads(raw) if raw.strip() else None
        except urllib.error.HTTPError as e:
            raise IqError(f"{method} {path} -> HTTP {e.code} {e.read()[:300]!r}") from e

    def ensure_labels(self) -> list[str]:
        """Crée les labels manquants au niveau de l'organisation. Renvoie ceux créés."""
        existing = {l.get("label") for l in self._req("GET", f"/api/v2/labels/organization/{self.org}") or []}
        created = []
        for label in ALL_LABELS:
            if label in existing:
                continue
            kind = "review" if label == "ai-review" else label.split("-")[1]
            self._req("POST", f"/api/v2/labels/organization/{self.org}", {
                "label": label,
                "color": COLORS.get(kind, "dark-blue"),
                "description": LABEL_DESCRIPTIONS.get(label, "")[:255],
            })
            created.append(label)
        return created

    def assign(self, sha1: str, label: str) -> None:
        q = urllib.parse.quote
        self._req("POST", f"/api/v2/components/{q(sha1)}/labels/{q(label)}/organizations/{q(self.org)}")

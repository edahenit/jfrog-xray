"""Client minimal Artifactory + Xray (bibliothèque standard uniquement).

APIs utilisées (toutes documentées par JFrog) :
  GET  /artifactory/api/repositories                  liste des dépôts
  GET  /artifactory/api/repositories/{key}            configuration (url des remotes)
  POST /artifactory/api/search/aql                    inventaire des fichiers
  GET  /artifactory/{repo}/{path}                     lecture des petites métadonnées
  PUT  /artifactory/api/storage/{repo}/{path}?properties=...   pose des labels
  DELETE /artifactory/api/storage/{repo}/{path}?properties=... retrait des labels
  POST /xray/api/v1/dependencyGraph/artifact          composants d'un artefact
  GET/PUT /xray/api/v1/binMgr/default/repos           dépôts indexés par Xray
"""
from __future__ import annotations

import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Iterator

AQL_FIELDS = '"repo","path","name","size","modified","actual_sha1","sha256","property.*"'


class JFrogError(RuntimeError):
    pass


class JFrogClient:
    def __init__(self, url: str, token: str, *, timeout: int = 60, page: int = 5000,
                 cache_suffix: str = "-cache"):
        self.base = url.rstrip("/")
        if self.base.endswith("/artifactory"):
            self.base = self.base[: -len("/artifactory")]
        self.token = token
        self.timeout = timeout
        self.page = page
        self.cache_suffix = cache_suffix
        ca = os.environ.get("REQUESTS_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE")
        self.ctx = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()

    @classmethod
    def from_env(cls) -> "JFrogClient":
        url, token = os.environ.get("JF_URL"), os.environ.get("JF_ACCESS_TOKEN")
        if not url or not token:
            raise JFrogError("JF_URL et JF_ACCESS_TOKEN sont requis")
        return cls(url, token)

    # --- HTTP -------------------------------------------------------------------
    def _req(self, method: str, path: str, *, body: bytes | None = None,
             ctype: str = "application/json", raw: bool = False, retries: int = 3):
        url = f"{self.base}{path}"
        for attempt in range(retries):
            req = urllib.request.Request(url, data=body, method=method)
            req.add_header("Authorization", f"Bearer {self.token}")
            if body is not None:
                req.add_header("Content-Type", ctype)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout, context=self.ctx) as r:
                    data = r.read()
                    if raw:
                        return data
                    return json.loads(data) if data.strip() else None
            except urllib.error.HTTPError as e:
                if e.code in (429, 502, 503, 504) and attempt + 1 < retries:
                    time.sleep(2 ** attempt * 5)
                    continue
                detail = e.read()[:500].decode("utf-8", "replace")
                raise JFrogError(f"{method} {path} -> HTTP {e.code} {detail}") from e
            except urllib.error.URLError as e:
                if attempt + 1 < retries:
                    time.sleep(2 ** attempt * 5)
                    continue
                raise JFrogError(f"{method} {path} -> {e.reason}") from e
        raise JFrogError(f"{method} {path} : échec après {retries} essais")

    # --- Dépôts -------------------------------------------------------------------
    def list_repos(self) -> list[dict]:
        """[{key, rclass: local|remote|federated|virtual, package_type, url}]"""
        out = []
        for r in self._req("GET", "/artifactory/api/repositories") or []:
            rclass = str(r.get("type", "")).lower()
            entry = {
                "key": r["key"],
                "rclass": rclass,
                "package_type": str(r.get("packageType", "")).lower(),
                "url": "",
            }
            if rclass == "remote":
                cfg = self._req("GET", f"/artifactory/api/repositories/{urllib.parse.quote(r['key'])}") or {}
                entry["url"] = cfg.get("url", "")
            out.append(entry)
        return out

    def storage_repo(self, repo: dict) -> str:
        """Clé à utiliser pour AQL / propriétés : le cache pour un remote."""
        return repo["key"] + self.cache_suffix if repo["rclass"] == "remote" else repo["key"]

    # --- AQL ----------------------------------------------------------------------
    def aql(self, query: str) -> list[dict]:
        res = self._req("POST", "/artifactory/api/search/aql", body=query.encode(), ctype="text/plain")
        return (res or {}).get("results", [])

    def items(self, repo_key: str, modified_after: str | None = None,
              max_items: int | None = None) -> Iterator[dict]:
        """Fichiers d'un dépôt, paginés ; propriétés aplaties en dict."""
        crit = {"repo": repo_key, "type": "file"}
        if modified_after:
            crit["modified"] = {"$gt": modified_after}
        offset, seen = 0, 0
        while True:
            q = (f"items.find({json.dumps(crit)}).include({AQL_FIELDS})"
                 f'.sort({{"$asc":["path","name"]}}).offset({offset}).limit({self.page})')
            rows = self.aql(q)
            for row in rows:
                props: dict[str, str] = {}
                for p in row.get("properties", []) or []:
                    k, v = p.get("key"), p.get("value", "")
                    props[k] = f"{props[k]},{v}" if k in props else v
                yield {
                    "repo": row["repo"],
                    "path": "" if row.get("path") == "." else row.get("path", ""),
                    "name": row["name"],
                    "size": row.get("size", 0),
                    "modified": row.get("modified", ""),
                    "sha1": row.get("actual_sha1", ""),
                    "sha256": row.get("sha256", ""),
                    "properties": props,
                }
                seen += 1
                if max_items and seen >= max_items:
                    return
            if len(rows) < self.page:
                return
            offset += self.page

    def archive_entries(self, repo_key: str, patterns: list[str]) -> list[dict]:
        """Fichiers de modèles DANS des archives indexées par Artifactory (best effort)."""
        out = []
        for pat in patterns:
            q = (f'items.find({{"repo":"{repo_key}","archive.entry.name":{{"$match":"{pat}"}}}})'
                 '.include("repo","path","name","actual_sha1","archive.entry.name","archive.entry.path")')
            try:
                rows = self.aql(q)
            except JFrogError:
                return out  # domaine archive non disponible : on ignore
            for row in rows:
                entries = [e.get("entry.name", "") for a in row.get("archives", []) or []
                           for e in a.get("entries", []) or []]
                out.append({
                    "repo": row["repo"],
                    "path": "" if row.get("path") == "." else row.get("path", ""),
                    "name": row["name"],
                    "sha1": row.get("actual_sha1", ""),
                    "entries": entries,
                })
        return out

    # --- Contenu ------------------------------------------------------------------
    def fetch_small(self, repo: str, path: str, name: str) -> bytes | None:
        rel = "/".join(p for p in (path.strip("/"), name) if p)
        try:
            return self._req("GET", f"/artifactory/{repo}/{urllib.parse.quote(rel)}", raw=True)
        except JFrogError:
            return None

    # --- Propriétés ---------------------------------------------------------------
    @staticmethod
    def _props_param(props: dict[str, str]) -> str:
        def esc(v: str) -> str:
            # ',' sépare les valeurs multiples (voulu) ; on échappe ';' '=' '|' '\\'
            for ch in ("\\", ";", "=", "|"):
                v = v.replace(ch, "\\" + ch)
            return v
        return ";".join(f"{k}={esc(str(v))}" for k, v in props.items())

    def set_props(self, repo: str, path: str, props: dict[str, str], recursive: bool = False) -> None:
        rel = urllib.parse.quote(path.strip("/"))
        q = urllib.parse.quote(self._props_param(props), safe="=;,\\")
        self._req("PUT", f"/artifactory/api/storage/{repo}/{rel}?properties={q}&recursive={int(recursive)}")

    def delete_props(self, repo: str, path: str, keys: list[str]) -> None:
        rel = urllib.parse.quote(path.strip("/"))
        q = urllib.parse.quote(",".join(keys), safe=",")
        self._req("DELETE", f"/artifactory/api/storage/{repo}/{rel}?properties={q}&recursive=0")

    def get_file(self, repo: str, path: str) -> bytes | None:
        try:
            return self._req("GET", f"/artifactory/{repo}/{urllib.parse.quote(path)}", raw=True)
        except JFrogError:
            return None

    def put_file(self, repo: str, path: str, data: bytes, ctype: str = "application/json") -> None:
        self._req("PUT", f"/artifactory/{repo}/{urllib.parse.quote(path)}", body=data, ctype=ctype)

    # --- Xray -----------------------------------------------------------------------
    def dependency_components(self, repo: str, path: str, name: str) -> list[str]:
        """Identifiants des composants (directs + transitifs) d'un artefact indexé."""
        rel = "/".join(p for p in (repo, path.strip("/"), name) if p)
        body = json.dumps({"path": f"default/{rel}"}).encode()
        try:
            res = self._req("POST", "/xray/api/v1/dependencyGraph/artifact", body=body)
        except JFrogError:
            return []
        ids: list[str] = []

        def walk(node):
            if isinstance(node, dict):
                cid = node.get("component_id")
                if isinstance(cid, str):
                    ids.append(cid)
                for v in node.values():
                    if isinstance(v, (list, dict)):
                        walk(v)
            elif isinstance(node, list):
                for v in node:
                    walk(v)

        walk((res or {}).get("components", []))
        return sorted(set(ids))

    def xray_indexed_repos(self) -> dict:
        return self._req("GET", "/xray/api/v1/binMgr/default/repos") or {}

    def xray_set_indexed_repos(self, config: dict) -> None:
        self._req("PUT", "/xray/api/v1/binMgr/default/repos", body=json.dumps(config).encode())

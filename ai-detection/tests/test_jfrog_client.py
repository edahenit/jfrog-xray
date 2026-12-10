"""Client HTTP contre un faux Artifactory/Xray local (chemins, AQL, encodage des propriétés)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import unquote

import pytest

from ai_detect.jfrog import JFrogClient

CALLS = []


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, obj, code=200):
        body = json.dumps(obj).encode() if not isinstance(obj, bytes) else obj
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        CALLS.append(("GET", self.path, self.headers.get("Authorization")))
        if self.path == "/artifactory/api/repositories":
            return self._send([{"key": "hf-remote", "type": "REMOTE", "packageType": "HuggingFaceML"},
                               {"key": "libs", "type": "LOCAL", "packageType": "Maven"}])
        if self.path == "/artifactory/api/repositories/hf-remote":
            return self._send({"key": "hf-remote", "url": "https://huggingface.co"})
        if self.path.startswith("/artifactory/ml-local/"):
            return self._send(b'{"architectures":["LlamaForCausalLM"]}')
        return self._send({"errors": []}, 404)

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()
        CALLS.append(("POST", self.path, body))
        if self.path == "/artifactory/api/search/aql":
            if "archive.entry" in body:
                return self._send({"results": [{"repo": "libs", "path": "a", "name": "m.zip",
                                                "archives": [{"entries": [{"entry.name": "llama.gguf"}]}]}]})
            offset = int(body.split(".offset(")[1].split(")")[0])
            rows = [] if offset else [
                {"repo": "libs", "path": ".", "name": "root.txt", "actual_sha1": "a"},
                {"repo": "libs", "path": "x", "name": "y.jar", "actual_sha1": "b",
                 "properties": [{"key": "ai.label", "value": "ai-genai-capability"},
                                {"key": "ai.label", "value": "ai-mixed-capability"}]},
            ]
            return self._send({"results": rows})
        if self.path == "/xray/api/v1/dependencyGraph/artifact":
            return self._send({"artifact": {"component_id": "docker://app:1"},
                               "components": [{"component_id": "pypi://langchain:0.3",
                                               "components": [{"component_id": "pypi://openai:1.5"}]}]})
        return self._send({}, 404)

    def do_PUT(self):
        CALLS.append(("PUT", self.path, None))
        self._send(b"")

    def do_DELETE(self):
        CALLS.append(("DELETE", self.path, None))
        self._send(b"")


@pytest.fixture(scope="module")
def client():
    srv = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield JFrogClient(f"http://127.0.0.1:{srv.server_port}/artifactory/", "tok", page=2)
    srv.shutdown()


def test_list_repos(client):
    repos = client.list_repos()
    assert repos[0] == {"key": "hf-remote", "rclass": "remote", "package_type": "huggingfaceml",
                        "url": "https://huggingface.co"}
    assert client.storage_repo(repos[0]) == "hf-remote-cache"
    assert client.storage_repo(repos[1]) == "libs"
    assert CALLS[0][2] == "Bearer tok"


def test_items_pagination_and_props(client):
    items = list(client.items("libs", modified_after="2026-01-01T00:00:00.000Z"))
    assert [i["name"] for i in items] == ["root.txt", "y.jar"]
    assert items[0]["path"] == ""
    assert items[1]["properties"]["ai.label"] == "ai-genai-capability,ai-mixed-capability"
    aql = [c for c in CALLS if c[1].endswith("/aql")][-1][2]
    assert '"modified": {"$gt": "2026-01-01T00:00:00.000Z"}' in aql


def test_set_and_delete_props_encoding(client):
    client.set_props("libs", "x/y z.jar", {"ai.label": "ai-genai-model,ai-review", "ai.rule": "a;b=c"})
    method, path, _ = CALLS[-1]
    assert method == "PUT" and path.startswith("/artifactory/api/storage/libs/x/y%20z.jar?properties=")
    assert unquote(path).endswith("properties=ai.label=ai-genai-model,ai-review;ai.rule=a\\;b\\=c&recursive=0")
    client.set_props("libs", "", {"ai.repo.status": "no-ai"})
    assert CALLS[-1][1].startswith("/artifactory/api/storage/libs/?properties=")
    client.delete_props("libs", "x/y.jar", ["ai.label", "ai.type"])
    assert CALLS[-1][1] == "/artifactory/api/storage/libs/x/y.jar?properties=ai.label,ai.type&recursive=0"


def test_dependency_graph_walk(client):
    assert client.dependency_components("apps", "app/1", "manifest.json") == ["pypi://langchain:0.3", "pypi://openai:1.5"]
    assert json.loads(CALLS[-1][2]) == {"path": "default/apps/app/1/manifest.json"}


def test_archive_entries_and_fetch(client):
    arc = client.archive_entries("libs", ["*.gguf"])
    assert arc[0]["entries"] == ["llama.gguf"]
    assert b"LlamaForCausalLM" in client.fetch_small("ml-local", "m/1", "config.json")
    assert client.fetch_small("other", "", "missing.json") is None

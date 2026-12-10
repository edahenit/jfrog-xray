"""Scénarios bout en bout sur une plateforme JFrog simulée."""

import pytest

from ai_detect.labeler import Labeler, write_reports
from ai_detect.rules import Rules
from ai_detect.scanner import Scanner, State


class FakePlatform:
    def __init__(self, repos, files, deps=None, archives=None):
        self.repos = repos
        self.files = files  # storage_key -> [items]
        self.deps = deps or {}  # "repo/path/name" -> [component ids]
        self.archives = archives or {}
        self.props = {}  # (repo, path) -> dict
        self.deleted = []

    def list_repos(self):
        return self.repos

    def storage_repo(self, repo):
        return repo["key"] + "-cache" if repo["rclass"] == "remote" else repo["key"]

    def items(self, repo_key, modified_after=None, max_items=None):
        for it in self.files.get(repo_key, []):
            if modified_after and it.get("modified", "") <= modified_after:
                continue
            yield {"properties": {}, "sha1": "s" + it["name"], "size": 10, **it}

    def archive_entries(self, repo_key, patterns):
        return self.archives.get(repo_key, [])

    def fetch_small(self, repo, path, name):
        return None

    def dependency_components(self, repo, path, name):
        return self.deps.get(f"{repo}/{path}/{name}", [])

    def set_props(self, repo, path, props):
        self.props[(repo, path)] = props

    def delete_props(self, repo, path, keys):
        self.deleted.append((repo, path))


@pytest.fixture
def rules():
    return Rules.load()


@pytest.fixture
def platform():
    repos = [
        {"key": "hf-remote", "rclass": "remote", "package_type": "huggingfaceml", "url": "https://huggingface.co"},
        {"key": "pypi-remote", "rclass": "remote", "package_type": "pypi", "url": "https://pypi.org"},
        {"key": "apps-docker-local", "rclass": "local", "package_type": "docker", "url": ""},
        {"key": "ml-generic-local", "rclass": "local", "package_type": "generic", "url": ""},
        {"key": "libs-local", "rclass": "local", "package_type": "maven", "url": ""},
        {"key": "pypi-virtual", "rclass": "virtual", "package_type": "pypi", "url": ""},
    ]
    files = {
        "hf-remote-cache": [{"path": "models/meta/llama/abc", "name": "model.safetensors", "modified": "2026-01-01"}],
        "pypi-remote-cache": [
            {"path": "openai/1.54", "name": "openai-1.54.0-py3-none-any.whl", "modified": "2026-01-01"},
            {"path": "requests/2.32", "name": "requests-2.32.0-py3-none-any.whl", "modified": "2026-01-01"},
        ],
        "apps-docker-local": [{"path": "chatbot/1.0.0", "name": "manifest.json", "modified": "2026-01-01"},
                              {"path": "billing/2.1.0", "name": "manifest.json", "modified": "2026-01-01"}],
        "ml-generic-local": [{"path": "fraud/v3", "name": "model.pkl", "modified": "2026-01-01"},
                             {"path": "fraud/v3", "name": "MLmodel", "modified": "2026-01-01"}],
        "libs-local": [{"path": "com/acme/core/1.0", "name": "core-1.0.jar", "modified": "2026-01-01"}],
    }
    deps = {"apps-docker-local/chatbot/1.0.0/manifest.json": [
        "pypi://langchain-core:0.3.1", "pypi://fastapi:0.115.0", "pypi://scikit-learn:1.5.0"]}
    return FakePlatform(repos, files, deps)


def test_full_scan_detects_and_labels(platform, rules, tmp_path):
    results = Scanner(platform, rules, State(), mode="full").run()
    by = {r.key: r for r in results}
    assert "pypi-virtual" not in by  # virtuels ignorés

    # 2.1 a) remote : point d'accès + contenu en cache
    assert by["hf-remote"].endpoint.status == "ai"
    assert by["pypi-remote"].endpoint.status == "not-ai"
    assert {f.label for f in by["pypi-remote"].findings} == {"ai-genai-capability"}

    # 2.1 b) local : dépendances transitives d'une image
    chat = [f for f in by["apps-docker-local"].findings if f.path == "chatbot/1.0.0/manifest.json"]
    assert {f.label for f in chat} == {"ai-genai-capability", "ai-traditional-capability"}
    assert not [f for f in by["apps-docker-local"].findings if "billing" in f.path]
    assert by["libs-local"].summary()["detected"] is False

    actions = Labeler(platform, apply=True).label(results)
    props = platform.props[("apps-docker-local", "chatbot/1.0.0/manifest.json")]
    assert props["ai.type"] == "mixed"
    assert props["ai.access"] == "dependency"
    assert "langchain-core:0.3.1" in props["ai.components"]
    assert platform.props[("libs-local", "")]["ai.repo.status"] == "no-ai"
    assert platform.props[("hf-remote-cache", "")]["ai.repo.endpoint"] == "ai"

    doc = write_reports(tmp_path, results, actions, {"mode": "full", "scope": "all", "apply": True})
    assert set(doc["new_repos_with_ai"]) == {"hf-remote", "pypi-remote", "apps-docker-local", "ml-generic-local"}
    assert (tmp_path / "ai-findings.csv").read_text().count("\n") > 5
    assert "chatbot" in (tmp_path / "ai-inventory.json").read_text()


def test_dry_run_writes_nothing(platform, rules):
    results = Scanner(platform, rules, State(), mode="full").run()
    actions = Labeler(platform, apply=False).label(results)
    assert actions and not platform.props


def test_new_mode_only_scans_new_or_changed(platform, rules):
    state = State()
    s1 = Scanner(platform, rules, state, mode="full")
    for r in s1.run():
        state.record({"key": r.key, "rclass": r.rclass, "package_type": r.package_type, "url": r.url},
                     "2026-06-01T00:00:00.000Z", r.summary())
    # une nouvelle demande de proxy + l'URL d'un proxy existant modifiée
    platform.repos.append({"key": "openai-remote", "rclass": "remote", "package_type": "generic",
                           "url": "https://api.openai.com"})
    platform.repos[1]["url"] = "https://download.pytorch.org/whl"
    results = {r.key: r for r in Scanner(platform, rules, state, mode="new").run()}
    assert results["openai-remote"].status == "new" and results["openai-remote"].scan_mode == "full"
    assert results["openai-remote"].endpoint.findings[0].label == "ai-genai-model"
    assert results["pypi-remote"].status == "changed"
    assert results["pypi-remote"].endpoint.findings[0].label == "ai-mixed-capability"
    assert results["libs-local"].scan_mode == "skipped"


def test_incremental_scans_only_recent_items(platform, rules):
    state = State()
    for r in Scanner(platform, rules, state, mode="full").run():
        state.record({"key": r.key, "rclass": r.rclass, "package_type": r.package_type, "url": r.url},
                     "2026-06-01T00:00:00.000Z", r.summary())
    platform.files["ml-generic-local"].append({"path": "chat/v1", "name": "qwen2-7b-instruct-q4.gguf",
                                               "modified": "2026-07-01"})
    res = {r.key: r for r in Scanner(platform, rules, state, mode="incremental").run()}
    ml = res["ml-generic-local"]
    assert ml.scan_mode == "incremental" and ml.items_scanned == 1
    assert ml.findings[0].label == "ai-genai-model"


def test_idempotent_and_cleanup(platform, rules):
    results = Scanner(platform, rules, State(), mode="full").run()
    Labeler(platform, apply=True).label(results)
    # 2e passage : propriétés déjà présentes -> pas de réécriture des artefacts
    for key, items in platform.files.items():
        for it in items:
            rel = f"{it['path']}/{it['name']}"
            if (key, rel) in platform.props:
                it["properties"] = dict(platform.props[(key, rel)])
    # un ancien label sur un artefact qui n'est plus de l'IA
    platform.files["libs-local"][0]["properties"] = {"ai.detected": "true", "ai.label": "ai-genai-capability"}
    results = Scanner(platform, rules, State(), mode="full").run()
    actions = Labeler(platform, apply=True).label(results)
    artifact_writes = [a for a in actions if a.kind == "set-props" and a.path]
    assert artifact_writes == []
    assert ("libs-local", "com/acme/core/1.0/core-1.0.jar") in platform.deleted


def test_iq_sink(platform, rules):
    class FakeIq:
        def __init__(self):
            self.assigned = []

        def ensure_labels(self):
            return ["ai-genai-model"]

        def assign(self, sha1, label):
            self.assigned.append((sha1, label))

    iq = FakeIq()
    results = Scanner(platform, rules, State(), mode="full", scope="remote").run()
    Labeler(platform, apply=True, iq=iq).label(results)
    assert ("sopenai-1.54.0-py3-none-any.whl", "ai-genai-capability") in iq.assigned


def test_incremental_keeps_repo_level_labels(platform, rules):
    state = State()
    for r in Scanner(platform, rules, state, mode="full").run():
        state.record({"key": r.key, "rclass": r.rclass, "package_type": r.package_type, "url": r.url},
                     "2026-06-01T00:00:00.000Z", r.summary())
    platform.files["ml-generic-local"].append({"path": "x", "name": "notes.txt", "modified": "2026-07-01"})
    platform.files["apps-docker-local"].append({"path": "chat2/1.0", "name": "readme.txt", "modified": "2026-07-01"})
    platform.files["libs-local"].append({"path": "ai/1.0", "name": "x.gguf", "modified": "2026-07-01"})
    results = Scanner(platform, rules, state, mode="incremental").run()
    Labeler(platform, apply=True).label(results)
    # rien de neuf : la synthèse existante n'est pas écrasée par "no-ai"
    assert ("ml-generic-local", "") not in platform.props
    # du neuf : fusion avec l'existant
    libs = {r.key: r for r in results}["libs-local"]
    state.record({"key": "libs-local", "rclass": "local", "package_type": "maven", "url": ""},
                 "2026-07-02T00:00:00.000Z", libs.summary(), merge=True)
    assert state.labels("libs-local") == ["ai-genai-model"]
    assert platform.props[("libs-local", "")]["ai.repo.status"] == "ai-detected"

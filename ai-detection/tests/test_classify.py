import json

import pytest

from ai_detect.classify import (
    classify_component,
    classify_url,
    coordinates,
    detect_models,
    metadata_type,
    parse_component_id,
)
from ai_detect.rules import Rules
from ai_detect.taxonomy import Access, AiType, Asset, merge_types


@pytest.fixture(scope="module")
def rules():
    return Rules.load()


# --- 2.1 a) URL ----------------------------------------------------------------
@pytest.mark.parametrize(
    "url,status,label",
    [
        ("https://huggingface.co", "ai", "ai-mixed-model"),
        ("https://api.openai.com/v1", "ai", "ai-genai-model"),
        ("https://my-res.openai.azure.com/openai", "ai", "ai-genai-model"),
        ("https://bedrock-runtime.eu-west-3.amazonaws.com", "ai", "ai-genai-model"),
        ("https://rekognition.eu-west-1.amazonaws.com", "ai", "ai-traditional-model"),
        ("https://download.pytorch.org/whl/cu124", "ai", "ai-mixed-capability"),
        ("https://github.com/ggml-org/llama.cpp/releases", "ai", "ai-genai-capability"),
        ("https://llm-gateway.corp.example.com", "review", "ai-review"),
        ("registry.ollama.ai", "ai", "ai-genai-model"),
    ],
)
def test_ai_urls(rules, url, status, label):
    v = classify_url(url, rules)
    assert v.status == status
    assert label in {f.label for f in v.findings}


@pytest.mark.parametrize("url", ["https://pypi.org/simple", "https://registry.npmjs.org",
                                 "https://github.com/apache/commons-lang", "https://example.org/mail"])
def test_neutral_urls(rules, url):
    v = classify_url(url, rules)
    assert v.status == "not-ai" and v.exit_code == 0


def test_url_package_type_wins(rules):
    v = classify_url("https://mirror.internal", rules, package_type="huggingfaceml")
    assert v.status == "ai" and v.findings[0].asset == Asset.MODEL


def test_exact_host_beats_glob(rules):
    v = classify_url("https://router.huggingface.co/v1", rules)
    assert v.findings[0].rule == "url.huggingface-inference"
    assert v.findings[0].access == Access.HOSTED_API


# --- 2.1 b) composants -----------------------------------------------------------
@pytest.mark.parametrize(
    "eco,name,label",
    [
        ("pypi", "LangChain_Community", "ai-genai-capability"),
        ("pypi", "openai", "ai-genai-capability"),
        ("pypi", "scikit-learn", "ai-traditional-capability"),
        ("pypi", "torch", "ai-mixed-capability"),
        ("conda", "xgboost", "ai-traditional-capability"),
        ("npm", "@langchain/openai", "ai-genai-capability"),
        ("npm", "@anthropic-ai/sdk", "ai-genai-capability"),
        ("maven", "dev.langchain4j:langchain4j-open-ai", "ai-genai-capability"),
        ("gav", "org.apache.spark:spark-mllib_2.13", "ai-traditional-capability"),
        ("go", "github.com/openai/openai-go/option", "ai-genai-capability"),
        ("nuget", "Microsoft.SemanticKernel.Core", "ai-genai-capability"),
        ("nuget", "Microsoft.ML", "ai-traditional-capability"),
        ("docker", "library/ollama/ollama", "ai-genai-capability"),
        ("docker", "qdrant/qdrant", "ai-genai-capability"),
    ],
)
def test_components(rules, eco, name, label):
    f = classify_component(eco, name, rules)
    assert f is not None and f.label == label


@pytest.mark.parametrize("eco,name", [("pypi", "requests"), ("npm", "react"), ("maven", "org.slf4j:slf4j-api"),
                                      ("docker", "library/nginx"), ("pypi", "aiohttp")])
def test_non_ai_components(rules, eco, name):
    assert classify_component(eco, name, rules) is None


def test_parse_component_id():
    assert parse_component_id("pypi://langchain:0.3.1") == ("pypi", "langchain", "0.3.1")
    assert parse_component_id("gav://dev.langchain4j:langchain4j:1.0.0") == ("maven", "dev.langchain4j:langchain4j", "1.0.0")
    assert parse_component_id("npm://@langchain/core:0.3.0") == ("npm", "@langchain/core", "0.3.0")
    assert parse_component_id("generic://sha256:abc/x") is None


@pytest.mark.parametrize(
    "ptype,item,expected",
    [
        ("pypi", {"path": "openai/1.0", "name": "openai-1.54.0-py3-none-any.whl"}, ("pypi", "openai")),
        ("pypi", {"path": "x", "name": "llama_index_core-0.12.0.tar.gz"}, ("pypi", "llama_index_core")),
        ("npm", {"path": "@langchain/core/-", "name": "core-0.3.0.tgz"}, ("npm", "@langchain/core")),
        ("maven", {"path": "dev/langchain4j/langchain4j/1.0.0", "name": "langchain4j-1.0.0.jar"},
         ("maven", "dev.langchain4j:langchain4j")),
        ("go", {"path": "github.com/tmc/langchaingo/@v", "name": "v0.1.12.zip"}, ("go", "github.com/tmc/langchaingo")),
        ("nuget", {"path": "", "name": "Microsoft.ML.4.0.0.nupkg"}, ("nuget", "Microsoft.ML")),
        ("docker", {"path": "ollama/ollama/0.5.1", "name": "manifest.json"}, ("docker", "ollama/ollama/0.5.1")),
    ],
)
def test_coordinates(ptype, item, expected):
    got = coordinates(ptype, item)
    if ptype == "docker":
        assert got == ("docker", "ollama/ollama")
    else:
        assert got == expected


# --- 2.1 b) modèles ---------------------------------------------------------------
def _items(folder, *names):
    return [{"path": folder, "name": n, "size": 100, "sha1": f"sha-{n}"} for n in names]


def test_llm_by_config(rules):
    cfg = json.dumps({"architectures": ["LlamaForCausalLM"], "model_type": "llama"}).encode()
    items = _items("models/acme/llm-7b", "config.json", "model-00001-of-00002.safetensors", "tokenizer.json")
    fs = detect_models("ml-local", items, rules, fetch=lambda r, p, n: cfg if n == "config.json" else None)
    assert len(fs) == 1
    assert fs[0].label == "ai-genai-model" and fs[0].confidence == "high"


def test_classifier_by_model_card(rules):
    card = b"---\nlicense: mit\npipeline_tag: text-classification\n---\n# Model\n"
    items = _items("nlp/sentiment", "README.md", "model.safetensors")
    fs = detect_models("ml-local", items, rules, fetch=lambda r, p, n: card if n == "README.md" else None)
    assert fs[0].label == "ai-traditional-model"


def test_gguf_is_genai_without_metadata(rules):
    fs = detect_models("generic-local", _items("dl", "mistral-7b-q4.gguf"), rules)
    assert fs[0].ai_type == AiType.GENAI


def test_bare_safetensors_needs_review(rules):
    fs = detect_models("generic-local", _items("blobs", "weights.safetensors"), rules)
    assert fs[0].label == "ai-undetermined-model" and fs[0].needs_review


def test_name_hint(rules):
    fs = detect_models("generic-local", _items("vision/yolo-v8", "best.pt"), rules)
    assert fs[0].label == "ai-traditional-model" and fs[0].confidence == "medium"


def test_weak_formats_need_corroboration(rules):
    assert detect_models("generic-local", _items("app/lib", "data.bin", "cache.pkl"), rules) == []
    fs = detect_models("generic-local", _items("fraud/model", "clf.pkl"), rules)
    assert fs and fs[0].label == "ai-traditional-model" and fs[0].needs_review


def test_lora_adapter_genai(rules):
    fs = detect_models("ml-local", _items("ft", "adapter_model.safetensors", "adapter_config.json"), rules,
                       fetch=lambda r, p, n: b'{"task_type": "CAUSAL_LM"}')
    assert fs[0].label == "ai-genai-model"


def test_mlflow_flavors(rules):
    ml = b"flavors:\n  python_function: {}\n  sklearn: {sklearn_version: 1.5}\n"
    assert metadata_type({"MLmodel": ml}, rules)[0] == AiType.TRADITIONAL


def test_random_config_json_ignored(rules):
    assert metadata_type({"config.json": b'{"port": 8080}'}, rules) is None


def test_merge_types():
    assert merge_types(["genai", "traditional"]) == AiType.MIXED
    assert merge_types(["genai", "undetermined"]) == AiType.GENAI
    assert merge_types([]) == AiType.UNDETERMINED

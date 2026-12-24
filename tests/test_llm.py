"""Which arguments each provider is built with. Fake classes stand in for the clients, so no network and no extra."""

import sys
import types

import pytest

from agent import llm


class Chat:
    """Records how it was built."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("DEMO_LLM", "GOOGLE_API_KEY", "DEMO_THINK", "DEMO_NUM_CTX", "DEMO_TIMEOUT", "DEMO_RPM",
                 "OLLAMA_BASE_URL", "OPENAI_BASE_URL", "OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setitem(sys.modules, "langchain_ollama", types.SimpleNamespace(ChatOllama=Chat))
    monkeypatch.setitem(sys.modules, "langchain_openai", types.SimpleNamespace(ChatOpenAI=Chat))
    monkeypatch.setitem(sys.modules, "langchain_google_genai", types.SimpleNamespace(ChatGoogleGenerativeAI=Chat))


def test_default_spec(monkeypatch):
    assert llm.default_spec() == "ollama:qwen3:4b"
    monkeypatch.setenv("GOOGLE_API_KEY", "x")
    assert llm.default_spec() == "gemini:gemini-3.5-flash"
    monkeypatch.setenv("DEMO_LLM", "openai:qwen3.5:4b")
    assert llm.default_spec() == "openai:qwen3.5:4b"


def test_existing_specs_are_built_as_before():
    assert llm.make_llm("ollama:qwen3:4b").kwargs == {"model": "qwen3:4b", "temperature": 0, "reasoning": True}
    assert llm.make_llm("gemini:gemini-3.5-flash").kwargs == {"model": "gemini-3.5-flash", "temperature": 0,
                                                              "max_retries": 1, "rate_limiter": None}
    with pytest.raises(ValueError, match="Unknown provider"):
        llm.make_llm("crystal:ball")


def test_ollama_model_names_keep_their_own_colon():
    assert llm.make_llm("ollama:qwen3.5:4b").kwargs["model"] == "qwen3.5:4b"
    assert llm.make_llm("openai:granite4.1:8b").kwargs["model"] == "granite4.1:8b"


@pytest.mark.parametrize("value, sent", [("on", True), ("off", False), ("auto", None), ("OFF", False),
                                         ("low", "low"), ("high", "high")])
def test_ollama_thinking_is_set_by_the_environment(monkeypatch, value, sent):
    monkeypatch.setenv("DEMO_THINK", value)
    got = llm.make_llm("ollama:granite4.1:8b").kwargs["reasoning"]
    assert got == sent and type(got) is type(sent)


def test_a_wrong_thinking_value_is_refused(monkeypatch):
    monkeypatch.setenv("DEMO_THINK", "maybe")
    with pytest.raises(ValueError, match="use on, off, auto, low, medium or high"):
        llm.make_llm("ollama:qwen3:4b")


def test_ollama_address_context_and_timeout(monkeypatch):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://192.168.1.20:11434")
    monkeypatch.setenv("DEMO_NUM_CTX", "16384")
    monkeypatch.setenv("DEMO_TIMEOUT", "300")
    assert llm.make_llm("ollama:qwen3:4b").kwargs == {
        "model": "qwen3:4b", "temperature": 0, "reasoning": True, "base_url": "http://192.168.1.20:11434",
        "num_ctx": 16384, "client_kwargs": {"timeout": 300.0}}


def test_openai_compatible_server_defaults_to_this_machine():
    assert llm.make_llm("openai:qwen3:4b").kwargs == {
        "model": "qwen3:4b", "temperature": 0, "base_url": "http://localhost:11434/v1", "api_key": "not-needed",
        "use_responses_api": False}


def test_openai_compatible_server_from_the_environment(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "http://localhost:8000/v1")   # vLLM, for example
    monkeypatch.setenv("OPENAI_API_KEY", "placeholder")
    monkeypatch.setenv("DEMO_TIMEOUT", "120")
    assert llm.make_llm("openai:Qwen/Qwen3-4B").kwargs == {
        "model": "Qwen/Qwen3-4B", "temperature": 0, "base_url": "http://localhost:8000/v1", "api_key": "placeholder",
        "use_responses_api": False, "timeout": 120.0}


@pytest.mark.parametrize("spec, module, extra", [("openai:qwen3:4b", "langchain_openai", "openai"),
                                                 ("ollama:qwen3:4b", "langchain_ollama", "ollama")])
def test_a_missing_extra_names_what_to_install(monkeypatch, spec, module, extra):
    monkeypatch.setitem(sys.modules, module, None)   # makes the import fail
    with pytest.raises(ImportError, match=f"uv sync --extra {extra}"):
        llm.make_llm(spec)

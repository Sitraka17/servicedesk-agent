"""Chat model selection. DEMO_LLM picks the provider and model, e.g.

  gemini:gemini-3.5-flash      (needs GOOGLE_API_KEY)
  ollama:qwen3:4b              (local, needs `ollama pull qwen3:4b`)
  anthropic:claude-haiku-4-5   (needs ANTHROPIC_API_KEY)
  openai:qwen3:4b              (any server that speaks the OpenAI chat API, see below)

Without DEMO_LLM: Gemini if GOOGLE_API_KEY is set, otherwise Ollama.

The chat model only talks: it explains and asks before a write. It never reads a metric series,
the numbers come from predict/.

Open-weights models served locally, two ways:

1. ollama:<model>, the native Ollama API. Settings, all optional:
     OLLAMA_BASE_URL   address of the server, default the one of the Ollama client (http://127.0.0.1:11434)
     DEMO_THINK        on (default, as before), off, auto (leave it to the model), or low, medium, high.
                       A model that cannot think refuses "on": use auto or off for those.
     DEMO_NUM_CTX      context length in tokens. Ollama's own default is short on a 16 GB machine.
     DEMO_TIMEOUT      seconds before a call is given up. No limit by default.

2. openai:<model>, for vLLM, the llama.cpp server, LM Studio, or the compatible endpoint of Ollama.
   Needs the extra: uv sync --extra openai
     OPENAI_BASE_URL   address ending in /v1. Default http://localhost:11434/v1, never a hosted service.
     OPENAI_API_KEY    most local servers ignore it, a placeholder is sent when it is not set.
     DEMO_TIMEOUT      as above.
   The server must have tool calling switched on (vLLM and llama.cpp need a flag for it). This way
   does not set the context length and drops the thinking text, so for Ollama the first way is better.

Not verified: I have not run the agent through the openai: provider against a live server yet. The
tests check what is handed to the client, with no network.
"""

import os

EXTRAS = {"gemini": "gemini", "ollama": "ollama", "anthropic": "anthropic", "openai": "openai"}
LOCAL_OPENAI_URL = "http://localhost:11434/v1"
THINK = {"on": True, "true": True, "1": True, "off": False, "false": False, "0": False, "auto": None,
         "low": "low", "medium": "medium", "high": "high"}


def default_spec() -> str:
    if os.environ.get("DEMO_LLM"):
        return os.environ["DEMO_LLM"]
    if os.environ.get("GOOGLE_API_KEY"):
        return "gemini:gemini-3.5-flash"
    return "ollama:qwen3:4b"


def rate_limiter():
    """Client-side throttle. DEMO_RPM=4 keeps under the Gemini free tier (5 requests per minute)."""
    rpm = float(os.environ.get("DEMO_RPM", "0"))
    if not rpm:
        return None
    from langchain_core.rate_limiters import InMemoryRateLimiter

    return InMemoryRateLimiter(requests_per_second=rpm / 60, check_every_n_seconds=0.5, max_bucket_size=1)


def _load(module: str, name: str, provider: str):
    """Import a chat class, or say which extra is missing."""
    import importlib

    try:
        return getattr(importlib.import_module(module), name)
    except ImportError as exc:
        raise ImportError(f"DEMO_LLM={provider}:... needs the optional extra {EXTRAS[provider]!r}: "
                          f"run `uv sync --extra {EXTRAS[provider]}`.") from exc


def _setting(name: str) -> str:
    return os.environ.get(name, "").strip()


def think() -> bool | str | None:
    """DEMO_THINK as the value Ollama takes. Not set means on, which is what this project always sent."""
    value = _setting("DEMO_THINK").lower() or "on"
    if value not in THINK:
        raise ValueError(f"DEMO_THINK={value!r}: use on, off, auto, low, medium or high.")
    return THINK[value]


def ollama_options() -> dict:
    """The optional Ollama settings that are set in the environment, and only those."""
    options: dict = {"reasoning": think()}
    if _setting("OLLAMA_BASE_URL"):
        options["base_url"] = _setting("OLLAMA_BASE_URL")
    if _setting("DEMO_NUM_CTX"):
        options["num_ctx"] = int(_setting("DEMO_NUM_CTX"))
    if _setting("DEMO_TIMEOUT"):
        options["client_kwargs"] = {"timeout": float(_setting("DEMO_TIMEOUT"))}
    return options


def openai_options() -> dict:
    """Settings for a server that speaks the OpenAI chat API. The default address is this machine."""
    options: dict = {
        "base_url": _setting("OPENAI_BASE_URL") or LOCAL_OPENAI_URL,
        "api_key": _setting("OPENAI_API_KEY") or "not-needed",
        "use_responses_api": False,  # local servers implement chat completions, not always the newer API
    }
    if _setting("DEMO_TIMEOUT"):
        options["timeout"] = float(_setting("DEMO_TIMEOUT"))
    return options


def make_llm(spec: str | None = None):
    spec = spec or default_spec()
    provider, _, model = spec.partition(":")
    if provider == "gemini":
        chat = _load("langchain_google_genai", "ChatGoogleGenerativeAI", provider)
        return chat(model=model, temperature=0, max_retries=1, rate_limiter=rate_limiter())
    if provider == "ollama":
        return _load("langchain_ollama", "ChatOllama", provider)(model=model, temperature=0, **ollama_options())
    if provider == "anthropic":
        return _load("langchain_anthropic", "ChatAnthropic", provider)(model=model, temperature=0)
    if provider == "openai":
        return _load("langchain_openai", "ChatOpenAI", provider)(model=model, temperature=0, **openai_options())
    raise ValueError(f"Unknown provider in DEMO_LLM={spec!r}")

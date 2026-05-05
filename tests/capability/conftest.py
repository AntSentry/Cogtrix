"""Capability test fixtures.

Model configuration via environment variables.

    CEREBRAS_API_KEY         — Cerebras API key (preferred CI provider, 30 RPM free)
    CEREBRAS_MODEL           — Cerebras model override (default: gpt-oss-120b)
    OPENROUTER_API_KEY       — OpenRouter API key (fallback when Cerebras is absent)
    CAPABILITY_LLM_BASE_URL  — override base URL for a local cluster
    CAPABILITY_LLM_MODEL     — override model for a local cluster
    CAPABILITY_LLM_API_KEY   — override API key for a local cluster

CI default: Cerebras gpt-oss-120b (fast, 30 RPM, tool calling).
Falls back to OpenRouter free-tier models if CEREBRAS_API_KEY is absent.
The first provider that responds to a 30-second probe is used for the session.

Local cluster example:
    export CAPABILITY_LLM_BASE_URL="http://your-cluster/v1"
    export CAPABILITY_LLM_MODEL="qwen3"
    export CAPABILITY_LLM_API_KEY="not-required"
    pytest tests/capability/ -m capability -v
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

_TODAY = datetime.now().strftime("%B %-d, %Y")

_CEREBRAS_BASE_URL = "https://api.cerebras.ai/v1"
# Try gpt-oss-120b first (OpenAI open-source program on Cerebras), then
# llama-3.3-70b as fallback if the primary model is unavailable.
_CEREBRAS_DEFAULT_MODEL = "gpt-oss-120b"
_CEREBRAS_FALLBACK_MODELS = ["llama-3.3-70b", "llama3.1-70b"]
_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# OpenRouter fallback chain — three different upstream providers.
_OPENROUTER_MODELS = [
    "google/gemma-4-31b-it:free",  # Google AI Studio
    "nvidia/nemotron-3-super-120b-a12b:free",  # NVIDIA
    "tencent/hy3-preview:free",  # Tencent
]

# Cerebras (primary CI provider) — fast, 30 RPM, tool calling
_CEREBRAS_KEY = os.environ.get("CEREBRAS_API_KEY")
_CEREBRAS_MODEL = os.environ.get("CEREBRAS_MODEL", _CEREBRAS_DEFAULT_MODEL)

_BASE_URL = os.environ.get("CAPABILITY_LLM_BASE_URL", _OPENROUTER_BASE_URL)
_MODEL = os.environ.get("CAPABILITY_LLM_MODEL")
_API_KEY = os.environ.get("CAPABILITY_LLM_API_KEY") or os.environ.get("OPENROUTER_API_KEY")

# ---------------------------------------------------------------------------
# Module-level skip when no API key is available
# ---------------------------------------------------------------------------

pytestmark = pytest.mark.capability


@pytest.fixture(scope="session", autouse=True)
def require_llm_key() -> None:
    if not _CEREBRAS_KEY and not _API_KEY:
        pytest.skip(
            "No LLM API key found. Set CEREBRAS_API_KEY (preferred CI provider), "
            "OPENROUTER_API_KEY (OpenRouter fallback), "
            "or CAPABILITY_LLM_API_KEY (local cluster).",
            allow_module_level=True,
        )


# ---------------------------------------------------------------------------
# LLM — probe-based provider selection
# ---------------------------------------------------------------------------


def _make_llm(model: str, base_url: str, api_key: str | None) -> Any:
    from src.agent.core import create_llm_from_provider_config
    from src.config import ModelConfig, ProviderConfig

    pc = ProviderConfig(
        name="capability-llm",
        type="openai",
        base_url=base_url,
        api_key=api_key or "",
    )
    mc = ModelConfig(
        provider="capability-llm",
        model=model,
        temperature=0.0,
    )
    return create_llm_from_provider_config(pc, mc)


def _probe(llm: Any, label: str) -> bool:
    """Return True if the LLM responds within 30 seconds without a rate-limit error.

    Uses a hard 30-second timeout so a queued/rate-limited request doesn't
    block the session setup for the full pytest test timeout (180s).
    """
    import concurrent.futures
    import logging as _logging

    from langchain_core.messages import HumanMessage

    _log = _logging.getLogger("cogtrix.capability.probe")

    def _call() -> None:
        llm.invoke([HumanMessage(content="hi")])

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_call)
            future.result(timeout=30)
        _log.info("Probe succeeded: %s", label)
        return True
    except concurrent.futures.TimeoutError:
        _log.warning("Probe timed out (30s): %s", label)
        return False
    except Exception as exc:
        exc_str = str(exc)
        if "401" in exc_str or "403" in exc_str or "unauthorized" in exc_str.lower():
            raise RuntimeError(f"Auth failed for {label}: {exc}") from exc
        _log.warning("Probe failed for %s: %s", label, exc_str[:120])
        # 429, 404, per-day limit, network errors — try next provider
        return False


def _cerebras_available_models() -> list[str]:
    """Return Cerebras model IDs available for the configured API key.

    Queries GET /v1/models to discover what models are actually available
    rather than guessing names. Falls back to a static list on any error.
    """
    import logging as _logging

    _log = _logging.getLogger("cogtrix.capability.probe")
    static_fallback = [_CEREBRAS_MODEL] + [
        m for m in _CEREBRAS_FALLBACK_MODELS if m != _CEREBRAS_MODEL
    ]
    try:
        import httpx

        r = httpx.get(
            f"{_CEREBRAS_BASE_URL}/models",
            headers={"Authorization": f"Bearer {_CEREBRAS_KEY}"},
            timeout=10.0,
        )
        if r.status_code == 200:
            data = r.json()
            ids = [m["id"] for m in data.get("data", []) if isinstance(m, dict)]
            if ids:
                # Always use ALL discovered models — the configured model may
                # not be accessible even if listed, so we need to probe all.
                # Put _CEREBRAS_MODEL first if present, then try the rest.
                ordered = sorted(ids, key=lambda m: (0 if m == _CEREBRAS_MODEL else 1))
                _log.warning("Cerebras available models: %s (will probe each)", ordered[:5])
                return ordered[:5]
        _log.warning("Cerebras /v1/models returned %d — using static list", r.status_code)
    except Exception as exc:
        _log.warning("Cerebras model discovery failed: %s — using static list", exc)
    return static_fallback


@pytest.fixture(scope="session")
def openrouter_llm():
    """Return the first available LLM using probe-based provider selection.

    Priority:
      1. Cerebras gpt-oss-120b (CEREBRAS_API_KEY) — 3000 tok/s, 30 RPM
      2. Local cluster override (CAPABILITY_LLM_BASE_URL + CAPABILITY_LLM_MODEL)
      3. OpenRouter free-tier models in order (OPENROUTER_API_KEY)

    If all providers fail, the test suite fails with a clear error.
    Skipping is not used — a skip hides missing coverage.
    """
    # 1. Cerebras primary — fast, reliable, tool calling
    # Probe all available models in PARALLEL to avoid burning the first-test
    # 180s budget with sequential 30s timeouts per model.
    if _CEREBRAS_KEY:
        import concurrent.futures as _cf

        cerebras_models = _cerebras_available_models()

        def _probe_cerebras(cm: str) -> tuple[str, Any] | None:
            llm = _make_llm(cm, _CEREBRAS_BASE_URL, _CEREBRAS_KEY)
            if _probe(llm, f"Cerebras/{cm}"):
                return (cm, llm)
            return None

        with _cf.ThreadPoolExecutor(max_workers=len(cerebras_models)) as pool:
            futures = {pool.submit(_probe_cerebras, cm): cm for cm in cerebras_models}
            for fut in _cf.as_completed(futures, timeout=35):
                result = fut.result()
                if result is not None:
                    # Cancel remaining probes and return the first success
                    for f in futures:
                        f.cancel()
                    return result[1]

    # 2. Local cluster override — use directly without probing
    if _MODEL and _BASE_URL != _OPENROUTER_BASE_URL:
        return _make_llm(_MODEL, _BASE_URL, _API_KEY)

    # 3. OpenRouter fallback chain
    if _API_KEY:
        models = [_MODEL] if _MODEL else _OPENROUTER_MODELS
        for model in models:
            llm = _make_llm(model, _OPENROUTER_BASE_URL, _API_KEY)
            if _probe(llm, f"OpenRouter/{model}"):
                return llm

    pytest.fail(
        "All LLM providers failed probe. "
        "Set CEREBRAS_API_KEY or OPENROUTER_API_KEY and ensure the provider is reachable."
    )


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def capability_tools() -> dict[str, Any]:
    """Return resolved tools for capability tests."""
    from src.registry import LazyToolProxy, ToolRegistry

    registry = ToolRegistry()
    all_tools = registry.load_all_tools()

    keep = {"search_web", "search_news", "http_get", "read_file", "get_current_datetime"}
    resolved: dict[str, Any] = {}
    for name, tool in all_tools.items():
        if name in keep:
            if isinstance(tool, LazyToolProxy):
                tool = tool._resolve()
            if tool is not None:
                resolved[name] = tool
    return resolved


# ---------------------------------------------------------------------------
# Registry mock
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def mock_registry() -> MagicMock:
    registry = MagicMock()
    registry.requires_confirmation.return_value = False
    return registry


# ---------------------------------------------------------------------------
# AgentRunConfig
# ---------------------------------------------------------------------------


@pytest.fixture
def capability_run_config(openrouter_llm, capability_tools, mock_registry):
    from src.orchestration.run_config import AgentRunConfig
    from src.orchestration.session_state import SessionState

    session_state = SessionState(no_confirm=True)

    return AgentRunConfig(
        llm=openrouter_llm,
        system_prompt=(
            f"Today's date is {_TODAY}. "
            "You are a helpful assistant. "
            "When asked to read a file, use read_file immediately. "
            "When asked about current prices, news, or events, always use search_web or search_news "
            "to find the latest information — never rely on training data for live prices. "
            "For commodity prices, exchange rates, and stock prices, include 'today', 'spot price', "
            "or 'live' plus the benchmark name in your search query "
            "(e.g. 'Brent crude oil spot price today', 'natural gas Henry Hub price today', "
            "'gold spot price today per troy ounce'). "
            "Always trust and present the results your tools return."
        ),
        available_tools=dict(capability_tools),
        active_tools_list=list(capability_tools.values()),
        context_compression=False,
        session_state=session_state,
        parallel_tool_execution=False,
    )

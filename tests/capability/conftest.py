"""Capability test fixtures.

Model configuration via environment variables — works for both local clusters
and CI (OpenRouter). All three variables are optional; unset ones fall back to
the OpenRouter/Gemma 4 defaults used in CI.

    CAPABILITY_LLM_BASE_URL  — OpenAI-compatible API base URL
                               default: https://openrouter.ai/api/v1
    CAPABILITY_LLM_MODEL     — model identifier as accepted by the endpoint
                               default: google/gemma-4-31b-it:free
    CAPABILITY_LLM_API_KEY   — API key ("not-required" for keyless local clusters)
                               falls back to OPENROUTER_API_KEY if unset

Local cluster example:
    export CAPABILITY_LLM_BASE_URL="http://your-cluster/v1"
    export CAPABILITY_LLM_MODEL="qwen3"
    export CAPABILITY_LLM_API_KEY="not-required"
    pytest tests/capability/ -m capability -v

CI (GitHub Actions): only OPENROUTER_API_KEY needs to be set as a secret.
The LLM is configured as a three-model fallback chain via LangChain
with_fallbacks() so a rate-limited primary never silently skips tests.
"""

from __future__ import annotations

import os
from datetime import datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

_TODAY = datetime.now().strftime("%B %-d, %Y")

_CEREBRAS_BASE_URL = "https://api.cerebras.ai/v1"
# Try both Cerebras models — gpt-oss-120b is larger; llama3.1-8b is the
# guaranteed-available fallback for keys that don't have gpt-oss access.
_CEREBRAS_MODELS = ["gpt-oss-120b", "llama3.1-8b"]
_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# OpenRouter fallback chain — three different upstream providers so a
# single-provider outage does not block CI.
_OPENROUTER_FALLBACK_MODELS = [
    "google/gemma-4-31b-it:free",  # Google AI Studio
    "nvidia/nemotron-3-super-120b-a12b:free",  # NVIDIA
    "tencent/hy3-preview:free",  # Tencent
]

# Provider selection:
#   Cerebras (preferred CI provider) — fast, 30 RPM free, tool calling
#   Fallback → explicit CAPABILITY_LLM_* vars → OpenRouter chain
_CEREBRAS_KEY = os.environ.get("CEREBRAS_API_KEY")
# Honour explicit CEREBRAS_MODEL; if unset, probe both Cerebras models in order.
_CEREBRAS_MODEL_OVERRIDE = os.environ.get("CEREBRAS_MODEL")

_BASE_URL = os.environ.get("CAPABILITY_LLM_BASE_URL", _OPENROUTER_BASE_URL)
_MODEL = os.environ.get("CAPABILITY_LLM_MODEL", _OPENROUTER_FALLBACK_MODELS[0])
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
            "CAPABILITY_LLM_API_KEY (local cluster), or OPENROUTER_API_KEY (OpenRouter).",
            allow_module_level=True,
        )


# ---------------------------------------------------------------------------
# LLM — Cerebras primary, OpenRouter fallback chain
# ---------------------------------------------------------------------------


def _make_cerebras_llm(model: str) -> Any:
    """Cerebras LLM: ~3000 tok/s, tool calling, 30 RPM free."""
    from src.agent.core import create_llm_from_provider_config
    from src.config import ModelConfig, ProviderConfig

    pc = ProviderConfig(
        name="cerebras",
        type="openai",
        base_url=_CEREBRAS_BASE_URL,
        api_key=_CEREBRAS_KEY,
    )
    mc = ModelConfig(
        provider="cerebras",
        model=model,
        temperature=0.0,
    )
    return create_llm_from_provider_config(pc, mc)


def _make_openrouter_llm(model: str) -> Any:
    """OpenRouter fallback — used when CEREBRAS_API_KEY is absent."""
    from src.agent.core import create_llm_from_provider_config
    from src.config import ModelConfig, ProviderConfig

    pc = ProviderConfig(
        name="openrouter",
        type="openai",
        base_url=_BASE_URL,
        api_key=_API_KEY,
    )
    mc = ModelConfig(
        provider="openrouter",
        model=model,
        temperature=0.0,
    )
    return create_llm_from_provider_config(pc, mc)


def _probe_llm(llm: Any, label: str) -> bool:
    """Return True if the LLM responds to a minimal ping.

    Returns False (try next provider) for:
      - HTTP 429: rate-limited
      - HTTP 404: model not found / no access
    Raises for HTTP 401/403 (bad credentials) — retrying won't help.
    """
    try:
        from langchain_core.messages import HumanMessage

        llm.invoke([HumanMessage(content="hi")])
        return True
    except Exception as exc:
        exc_str = str(exc)
        if "429" in exc_str or "ratelimit" in exc_str.lower():
            return False
        if (
            "404" in exc_str
            or "not_found" in exc_str.lower()
            or "does not exist" in exc_str.lower()
        ):
            return False
        if "401" in exc_str or "403" in exc_str or "unauthorized" in exc_str.lower():
            raise RuntimeError(f"LLM auth failed for {label}: {exc}") from exc
        # Any other error (network, timeout) — skip this provider, try next
        return False


@pytest.fixture(scope="session")
def openrouter_llm():
    """LLM resolved from an ordered provider list.

    Priority:
    1. Cerebras gpt-oss-120b  (CEREBRAS_API_KEY + CEREBRAS_MODEL)
    2. OpenRouter Gemma 4      (OPENROUTER_API_KEY)
    3. OpenRouter NVIDIA       (OPENROUTER_API_KEY, fallback)
    4. OpenRouter Tencent      (OPENROUTER_API_KEY, fallback)
    5. Local cluster           (CAPABILITY_LLM_BASE_URL + CAPABILITY_LLM_API_KEY)

    Each candidate is probed with a minimal call. The first that responds
    without a 429 is used for the entire test session. If all fail, the
    test suite errors — a skip is never used since it hides coverage gaps.
    """
    candidates: list[tuple[str, Any]] = []

    if _CEREBRAS_KEY:
        models = [_CEREBRAS_MODEL_OVERRIDE] if _CEREBRAS_MODEL_OVERRIDE else _CEREBRAS_MODELS
        for model in models:
            candidates.append((f"Cerebras {model}", _make_cerebras_llm(model)))

    if _API_KEY and _BASE_URL == _OPENROUTER_BASE_URL:
        for model in _OPENROUTER_FALLBACK_MODELS:
            candidates.append((f"OpenRouter {model}", _make_openrouter_llm(model)))
    elif _API_KEY:
        candidates.append((f"Custom {_MODEL}", _make_openrouter_llm(_MODEL)))

    if not candidates:
        pytest.skip("No LLM API key available.", allow_module_level=True)

    for label, llm in candidates:
        if _probe_llm(llm, label):
            return llm

    pytest.fail(
        "All LLM providers are unavailable (rate-limited or unreachable): "
        + ", ".join(label for label, _ in candidates)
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
            "When asked about current prices, news, or events, use search_web or search_news. "
            "For commodity prices, exchange rates, and stock prices always include "
            "'today', 'spot price', or 'live' plus the benchmark name in your search query "
            "(e.g. 'Brent crude oil price today', 'natural gas Henry Hub spot price today', "
            "'gold spot price today per troy ounce'). "
            "When your search returns URLs from commodity or financial price tracking sites "
            "(e.g. sites with 'price', 'bullion', 'spot', or 'live' in their name or URL), "
            "use http_get on the first such URL to fetch the live price from the page. "
            "These sites include live prices in their static HTML. "
            "Always trust and present the results your tools return."
        ),
        available_tools=dict(capability_tools),
        active_tools_list=list(capability_tools.values()),
        context_compression=False,
        session_state=session_state,
        parallel_tool_execution=False,
    )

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
_CEREBRAS_DEFAULT_MODEL = "gpt-oss-120b"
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
_CEREBRAS_MODEL = os.environ.get("CEREBRAS_MODEL", _CEREBRAS_DEFAULT_MODEL)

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


def _make_cerebras_llm() -> Any:
    """Cerebras gpt-oss-120b: 3000 tok/s, tool calling, 30 RPM free."""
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
        model=_CEREBRAS_MODEL,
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


@pytest.fixture(scope="session")
def openrouter_llm():
    """LLM with provider fallback chain.

    Priority:
    1. Cerebras gpt-oss-120b (CEREBRAS_API_KEY) — preferred CI provider
    2. Explicit CAPABILITY_LLM_* / OPENROUTER_API_KEY — local cluster or OpenRouter
    3. OpenRouter three-model fallback chain — if primary is rate-limited

    If all providers fail, the test fails with a clear error.
    Skipping is NOT used — a skip hides missing coverage.
    """
    if _CEREBRAS_KEY:
        # Cerebras primary + OpenRouter fallback chain
        primary = _make_cerebras_llm()
        fallbacks = [_make_openrouter_llm(m) for m in _OPENROUTER_FALLBACK_MODELS]
        return primary.with_fallbacks(fallbacks, exceptions_to_handle=(Exception,))

    if _API_KEY:
        # Local cluster or OpenRouter without Cerebras
        custom = _make_openrouter_llm(_MODEL)
        if _BASE_URL == _OPENROUTER_BASE_URL:
            # Add OpenRouter fallback chain
            remaining = [
                _make_openrouter_llm(m) for m in _OPENROUTER_FALLBACK_MODELS if m != _MODEL
            ]
            return custom.with_fallbacks(remaining, exceptions_to_handle=(Exception,))
        return custom

    pytest.skip("No LLM API key available.", allow_module_level=True)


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

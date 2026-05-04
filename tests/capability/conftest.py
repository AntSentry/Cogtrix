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

_OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"

# Primary model + two fallbacks — all free on OpenRouter, different upstream
# providers so they are unlikely to be rate-limited simultaneously.
_DEFAULT_MODEL = "google/gemma-4-31b-it:free"
_FALLBACK_MODELS = [
    "nvidia/nemotron-3-super-120b-a12b:free",  # NVIDIA upstream
    "tencent/hy3-preview:free",  # Tencent upstream
]

_BASE_URL = os.environ.get("CAPABILITY_LLM_BASE_URL", _OPENROUTER_BASE_URL)
_MODEL = os.environ.get("CAPABILITY_LLM_MODEL", _DEFAULT_MODEL)
_API_KEY = os.environ.get("CAPABILITY_LLM_API_KEY") or os.environ.get("OPENROUTER_API_KEY")

# ---------------------------------------------------------------------------
# Module-level skip when no API key is available
# ---------------------------------------------------------------------------

pytestmark = pytest.mark.capability


@pytest.fixture(scope="session", autouse=True)
def require_llm_key() -> None:
    if not _API_KEY:
        pytest.skip(
            "No LLM API key found. Set CAPABILITY_LLM_API_KEY (local cluster) "
            "or OPENROUTER_API_KEY (OpenRouter/CI).",
            allow_module_level=True,
        )


# ---------------------------------------------------------------------------
# LLM — primary + automatic fallback chain
# ---------------------------------------------------------------------------


def _make_llm(model: str) -> Any:
    """Create a single LLM instance pointing at the configured endpoint."""
    from src.agent.core import create_llm_from_provider_config
    from src.config import ModelConfig, ProviderConfig

    pc = ProviderConfig(
        name="capability-llm",
        type="openai",
        base_url=_BASE_URL,
        api_key=_API_KEY,
    )
    mc = ModelConfig(
        provider="capability-llm",
        model=model,
        temperature=0.0,
    )
    return create_llm_from_provider_config(pc, mc)


@pytest.fixture(scope="session")
def openrouter_llm():
    """LLM with automatic fallback chain.

    If the primary model is rate-limited (HTTP 429), LangChain's
    with_fallbacks() transparently retries with the next model in the
    list. If all three are unavailable, the test fails with a clear
    error — a skip is not acceptable because it hides missing coverage.
    """
    primary = _make_llm(_MODEL)

    # Only add OpenRouter fallbacks when using the OpenRouter endpoint.
    # A local cluster (e.g. qwen3-coder) does not need fallbacks.
    if _BASE_URL == _OPENROUTER_BASE_URL and _MODEL == _DEFAULT_MODEL:
        fallbacks = [_make_llm(m) for m in _FALLBACK_MODELS]
        return primary.with_fallbacks(fallbacks, exceptions_to_handle=(Exception,))

    return primary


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

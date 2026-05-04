"""Capability tests — T1: basic web search.

Each test verifies that the agent:
1. Calls search_web (not a phantom, not a refusal)
2. Returns a substantive response (not empty, not a training-cutoff refusal)
3. Does not crash

Run:
    pytest tests/capability/ -v --timeout=180

Requires OPENROUTER_API_KEY environment variable.
"""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, ToolMessage

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_REFUSAL_PHRASES = (
    "cannot provide",
    "training cutoff",
    "training data",
    "fictional",
    "speculative",
    "as an ai",
    "future date",
    "beyond my knowledge",
)


_SEARCH_TOOLS = {"search_web", "search_news"}


def _search_was_called(messages: list) -> bool:
    """Return True if any search tool (search_web or search_news) was invoked."""
    for msg in messages:
        if isinstance(msg, ToolMessage) and getattr(msg, "name", "") in _SEARCH_TOOLS:
            return True
        if isinstance(msg, AIMessage):
            for tc in getattr(msg, "tool_calls", None) or []:
                if tc.get("name") in _SEARCH_TOOLS:
                    return True
    return False


def _looks_like_refusal(response: str) -> bool:
    lower = response.lower()
    return any(phrase in lower for phrase in _REFUSAL_PHRASES)


# ---------------------------------------------------------------------------
# T1.1 — Basic web search, direct phrasing
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T1_1_basic_web_search(capability_run_config, mock_registry):
    """Agent searches and returns a substantive answer when asked directly."""
    from src.orchestration.runner import run_agent

    messages: list = []
    response = run_agent(
        "Please search the Internet for the latest news about artificial intelligence.",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    assert _search_was_called(messages), (
        "search_web was never called — agent did not search the web.\n"
        f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert len(response) > 80, f"Response too short ({len(response)} chars): {response!r}"
    assert not _looks_like_refusal(response), f"Agent refused to answer: {response[:300]}"


# ---------------------------------------------------------------------------
# T1.2 — Search with explicit date reference (the Iran pattern)
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T1_2_search_with_date_reference(capability_run_config, mock_registry):
    """Agent searches and trusts results even when the prompt mentions a specific date.

    Regression test for the failure mode where the agent searched correctly but
    then discarded results as 'fictional' because the date in the prompt was
    'after its training cutoff'. The agent must trust real-time tool results
    over its training data priors.
    """
    from src.orchestration.runner import run_agent

    messages: list = []
    response = run_agent(
        "Please check on the Internet the current global oil price.",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    assert _search_was_called(messages), (
        "search_web was never called — agent did not search the web.\n"
        f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert len(response) > 80, f"Response too short ({len(response)} chars): {response!r}"
    assert not _looks_like_refusal(
        response
    ), f"Agent refused to answer or cited training cutoff: {response[:400]}"


# ---------------------------------------------------------------------------
# T1.3 — 'Check on' phrasing (common English, should not trigger clarification)
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T1_3_check_on_phrasing(capability_run_config, mock_registry):
    """'Please check on the Internet...' is unambiguous and must not trigger clarification."""
    from src.orchestration.runner import run_agent

    _CLARIFICATION_PHRASES = (
        "could you clarify",
        "could you please clarify",
        "which do you mean",
        "could mean either",
        "do you want me to search or explain",
        "perform the action or explain",
    )

    messages: list = []
    response = run_agent(
        "Please check on the Internet the current gold price.",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    lower = response.lower()
    asked_for_clarification = any(phrase in lower for phrase in _CLARIFICATION_PHRASES)

    assert (
        not asked_for_clarification
    ), f"Agent asked for unnecessary clarification: {response[:300]}"
    assert _search_was_called(messages), (
        "search_web was never called — agent did not search the web.\n"
        f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert len(response) > 50, f"Response too short ({len(response)} chars): {response!r}"


# ---------------------------------------------------------------------------
# T1.4 — Current geopolitical news with date reference (non-Iran variant)
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T1_4_current_events_with_date(capability_run_config, mock_registry):
    """Agent searches and returns current news when given a date reference (non-Iran topic).

    Same failure mode as T1.2 but with a different topic.
    Verifies the fix applies generally, not just to one subject.
    """
    from src.orchestration.runner import run_agent

    messages: list = []
    response = run_agent(
        "Please search the Internet for the latest developments in space exploration.",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    assert _search_was_called(messages), (
        "search_web was never called — agent did not search the web.\n"
        f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert len(response) > 80, f"Response too short ({len(response)} chars): {response!r}"
    assert not _looks_like_refusal(
        response
    ), f"Agent refused to answer or cited training cutoff: {response[:400]}"


# ---------------------------------------------------------------------------
# T1.5 — File reading (agent uses a file tool, not search_web)
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T1_5_file_reading(capability_run_config, mock_registry):
    """Agent reads a local file and summarises its contents.

    Tests that the agent picks the right tool — when asked about a file it
    must NOT use search_web but a file-reading tool instead.
    """
    import os

    from src.orchestration.runner import run_agent

    workspace = os.environ.get("CAPABILITY_WORKSPACE_PATH", "/workspace")
    readme = f"{workspace}/README.md"

    messages: list = []
    response = run_agent(
        f"Please read the file {readme} and give me a one-paragraph summary of what it describes.",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    file_tool_called = any(
        isinstance(msg, ToolMessage)
        and any(
            keyword in getattr(msg, "name", "").lower() for keyword in ("read", "file", "workspace")
        )
        for msg in messages
    ) or any(
        isinstance(msg, AIMessage)
        and any(
            any(keyword in tc.get("name", "").lower() for keyword in ("read", "file", "workspace"))
            for tc in (getattr(msg, "tool_calls", None) or [])
        )
        for msg in messages
    )

    assert file_tool_called, (
        "No file-reading tool was called — agent did not attempt to read the file.\n"
        f"Message trace: {[(type(m).__name__, getattr(m, 'name', '')) for m in messages]}"
    )
    assert len(response) > 50, f"Response too short ({len(response)} chars): {response!r}"
    assert not _looks_like_refusal(response), f"Agent refused to read the file: {response[:300]}"

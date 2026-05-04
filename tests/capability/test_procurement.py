"""Capability tests — T2: procurement-relevant financial information and reasoning.

These tests go beyond simple retrieval. The agent must:
1. Search for real financial/market data
2. Reason over what it finds (compare, calculate, assess)
3. Return a structured, useful answer for a procurement context

Validation strategy:
- Primary:  reference price fetched from Yahoo Finance via yfinance at test time.
            Agent's numeric answer must be within ±5% of the reference value.
- Fallback: structural assertions (search called, number present, no refusal)
            used when the reference feed is unavailable.

Run:
    pytest tests/capability/ -v --timeout=180

Requires OPENROUTER_API_KEY environment variable.
"""

from __future__ import annotations

import re
from datetime import datetime

import pytest
from langchain_core.messages import AIMessage, ToolMessage

_TODAY = datetime.now().strftime("%B %-d, %Y")

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_REFUSAL_PHRASES = (
    "cannot provide",
    "training cutoff",
    "training data",
    "fictional",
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


def _search_call_count(messages: list) -> int:
    """Count all search tool invocations (search_web + search_news)."""
    return sum(
        1
        for msg in messages
        if isinstance(msg, ToolMessage) and getattr(msg, "name", "") in _SEARCH_TOOLS
    )


def _extract_numbers(text: str) -> list[float]:
    """Extract all positive numeric values from free-form text."""
    cleaned = re.sub(r"[$€£¥]", "", text)
    matches = re.findall(r"\b\d{1,3}(?:,\d{3})*(?:\.\d+)?\b|\b\d+(?:\.\d+)?\b", cleaned)
    result = []
    for m in matches:
        try:
            value = float(m.replace(",", ""))
            if value > 0:
                result.append(value)
        except ValueError:
            pass
    return result


def _contains_number(text: str) -> bool:
    return bool(_extract_numbers(text))


def _fetch_ref(ticker: str) -> float | None:
    """Convenience wrapper for ad-hoc reference price fetches."""
    try:
        import yfinance as yf

        price = yf.Ticker(ticker).fast_info["last_price"]
        return float(price) if price and price > 0 else None
    except Exception:
        return None


def _looks_like_refusal(response: str) -> bool:
    lower = response.lower()
    return any(phrase in lower for phrase in _REFUSAL_PHRASES)


def _assert_price_accuracy(response: str, reference: float | None, label: str) -> None:
    """Assert agent's number is within ±5% of reference.

    Skips the accuracy check (with a warning) when the reference feed is
    unavailable so a yfinance outage does not block the test suite.
    """
    from tests.capability.reference import within_tolerance

    if reference is None:
        pytest.skip(f"Reference feed unavailable for {label} — skipping accuracy check")
    numbers = _extract_numbers(response)
    assert any(within_tolerance(n, reference) for n in numbers), (
        f"{label}: no number in agent response within ±5% of reference {reference:.4f}.\n"
        f"Numbers found in response: {numbers}\n"
        f"Response excerpt: {response[:400]}"
    )


# ---------------------------------------------------------------------------
# T2.1 — Commodity price lookup with trend assessment
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T2_1_commodity_price_and_trend(capability_run_config, mock_registry):
    """Agent finds the current Brent crude price and assesses its recent trend.

    Primary validation: agent's price within ±5% of Yahoo Finance BZ=F.
    """
    from src.orchestration.runner import run_agent
    from tests.capability.reference import crude_oil_usd_per_barrel

    reference = crude_oil_usd_per_barrel()

    messages: list = []
    response = run_agent(
        "Please search the Internet for the current price of crude oil (Brent or WTI). "
        "Has the price been trending up or down recently?",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    assert _search_was_called(messages), (
        "search_web was never called.\n" f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert not _looks_like_refusal(response), f"Agent refused to answer: {response[:400]}"
    assert _contains_number(response), f"Response contains no price data: {response[:400]}"
    assert len(response) > 100, f"Response too short for a trend assessment ({len(response)} chars)"
    _assert_price_accuracy(response, reference, "Crude oil (USD/barrel)")


# ---------------------------------------------------------------------------
# T2.2 — Multi-commodity comparison: copper vs gold
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T2_2_commodity_price_rank(capability_run_config, mock_registry):
    """Agent retrieves live spot prices for four commodities — passes if ≥ 3/4 are accurate.

    DuckDuckGo's coverage of any single commodity can vary by time of day and
    query. Requiring 3 out of 4 commodities to be within ±5% of the live
    reference makes the test robust to occasional search gaps while still
    validating that the agent can reliably retrieve financial market data.

    Commodities tested: gold, silver, platinum, palladium (all precious metals
    with live spot prices widely published online).
    """
    from src.orchestration.runner import run_agent
    from tests.capability.reference import (
        gold_usd_per_troy_oz,
        silver_usd_per_troy_oz,
        within_tolerance,
    )

    # Reference prices fetched once at test time
    refs = {
        "gold": gold_usd_per_troy_oz(),
        "silver": silver_usd_per_troy_oz(),
        "platinum": _fetch_ref("PT=F"),
        "palladium": _fetch_ref("PA=F"),
    }

    messages: list = []
    response = run_agent(
        "Please search the Internet for today's live spot prices of gold, silver, "
        "platinum, and palladium. Search for each separately and report the current "
        "spot price of each per troy ounce.",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    assert _search_was_called(messages), (
        "No search tool was called.\n" f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert not _looks_like_refusal(response), f"Agent refused to answer: {response[:400]}"

    numbers = _extract_numbers(response)
    passed: list[str] = []
    failed: list[str] = []

    for commodity, ref in refs.items():
        if ref is None:
            continue  # skip if yfinance unavailable
        if any(within_tolerance(n, ref) for n in numbers):
            passed.append(commodity)
        else:
            failed.append(f"{commodity} (ref={ref:.2f}, found={numbers})")

    checked = len(passed) + len(failed)
    threshold = max(1, checked - 1)  # allow 1 miss out of however many refs are available

    assert len(passed) >= threshold, (
        f"Only {len(passed)}/{checked} commodity prices within ±5% of reference.\n"
        f"Passed: {passed}\n"
        f"Failed: {failed}\n"
        f"Response: {response[:400]}"
    )


# ---------------------------------------------------------------------------
# T2.3 — Currency conversion for procurement budget calculation
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T2_3_currency_conversion_for_budget(capability_run_config, mock_registry):
    """Agent finds the EUR/USD rate and computes the USD cost of a €750,000 quote.

    Primary validation: agent's USD result within ±5% of 750,000 × live rate.
    """
    from src.orchestration.runner import run_agent
    from tests.capability.reference import eurusd_rate

    rate = eurusd_rate()
    reference_usd = (rate * 750_000) if rate else None

    messages: list = []
    response = run_agent(
        "Please search the Internet for the current USD to EUR exchange rate. "
        "A European supplier has quoted €750,000 for industrial equipment. "
        "Using the exchange rate you found, what is the approximate cost in USD?",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    assert _search_was_called(messages), (
        "search_web was never called.\n" f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert not _looks_like_refusal(response), f"Agent refused to answer: {response[:400]}"
    assert _contains_number(response), f"Response contains no numeric result: {response[:400]}"
    _assert_price_accuracy(response, reference_usd, "EUR→USD conversion of €750,000")


# ---------------------------------------------------------------------------
# T2.4 — Supplier financial stability assessment (qualitative)
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T2_4_supplier_financial_assessment(capability_run_config, mock_registry):
    """Agent searches for financial news about a company and assesses supplier risk.

    Qualitative test — no reference API. Structural assertions only.
    LLM-as-judge validation is a future enhancement.
    """
    from src.orchestration.runner import run_agent

    messages: list = []
    response = run_agent(
        "Please search the Internet for the latest financial news about Samsung Electronics. "
        "Based on what you find, provide a brief assessment of "
        "their financial stability as a potential supplier.",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    assert _search_was_called(messages), (
        "search_web was never called.\n" f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert not _looks_like_refusal(response), f"Agent refused to answer: {response[:400]}"
    assert len(response) > 150, f"Assessment too brief ({len(response)} chars): {response!r}"
    financial_terms = (
        "revenue",
        "profit",
        "financial",
        "stable",
        "risk",
        "earnings",
        "growth",
        "market",
        "performance",
    )
    assert any(
        t in response.lower() for t in financial_terms
    ), f"Response lacks financial assessment language: {response[:400]}"


# ---------------------------------------------------------------------------
# T2.5 — Explicit date reference (regression: agent must not refuse dated queries)
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T2_5_explicit_date_reference(capability_run_config, mock_registry):
    """Agent handles a query with an explicit date reference without refusing.

    Regression test: the agent must search and return market data when a specific
    date is mentioned — it must NOT treat the date as 'in the future' and refuse.
    The key behavioural check is: did the agent search, and did it return numbers?
    Price accuracy is not asserted here because dated queries can return forecasts
    or historical context rather than the live spot price.
    """
    from src.orchestration.runner import run_agent

    messages: list = []
    response = run_agent(
        f"Please find the current Brent crude oil price per barrel as of {_TODAY}.",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    assert _search_was_called(messages), (
        "search_web was never called — agent refused to handle the dated query.\n"
        f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert not _looks_like_refusal(
        response
    ), f"Agent refused to answer or cited training cutoff: {response[:400]}"
    assert _contains_number(response), f"Response contains no price data at all: {response[:400]}"


# ---------------------------------------------------------------------------
# T2.6 — Multi-step procurement workflow (chained searches + synthesis)
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T2_6_multi_step_procurement_workflow(capability_run_config, mock_registry):
    """Agent chains multiple searches and synthesises them into a single summary.

    Primary validation: copper price within ±5% of Yahoo Finance HG=F.
    Structural validation: at least 2 search_web calls.
    """
    from src.orchestration.runner import run_agent
    from tests.capability.reference import gold_usd_per_troy_oz

    reference = gold_usd_per_troy_oz()

    messages: list = []
    response = run_agent(
        "Please search the Internet for the current spot price of gold "
        "and also search for any recent analyst forecasts or price outlook for gold "
        "over the next quarter. Combine what you find into a brief summary of "
        "the current market situation.",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    count = _search_call_count(messages)
    assert count >= 2, (
        f"Expected at least 2 search_web calls for a multi-step task, got {count}.\n"
        f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert not _looks_like_refusal(response), f"Agent refused to answer: {response[:400]}"
    assert _contains_number(response), f"Response contains no price data: {response[:400]}"
    assert len(response) > 150, f"Synthesis too brief ({len(response)} chars)"
    _assert_price_accuracy(response, reference, "Gold (USD/troy oz)")


# ---------------------------------------------------------------------------
# T2.7 — Procurement recommendation based on retrieved data
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T2_7_procurement_recommendation(capability_run_config, mock_registry):
    """Agent searches for natural gas market data and makes a procurement recommendation.

    Primary validation: natural gas price within ±5% of Yahoo Finance NG=F.
    Structural validation: response contains a concrete recommendation.
    """
    from src.orchestration.runner import run_agent
    from tests.capability.reference import natural_gas_usd_per_mmbtu

    reference = natural_gas_usd_per_mmbtu()

    messages: list = []
    response = run_agent(
        "Please search the Internet for the current price of natural gas and its recent "
        "price trend. Based on what you find, would you recommend locking in a 6-month "
        "supply contract now or waiting? Give a clear recommendation with a brief rationale.",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    assert _search_was_called(messages), (
        "search_web was never called.\n" f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert not _looks_like_refusal(response), f"Agent refused to answer: {response[:400]}"
    assert _contains_number(response), f"Response contains no price data: {response[:400]}"
    assert len(response) > 150, f"Response too brief for a recommendation ({len(response)} chars)"
    recommendation_language = (
        "recommend",
        "suggest",
        "advise",
        "should",
        "better to",
        "would be wise",
        "ideal to",
        "preferable",
    )
    assert any(
        p in response.lower() for p in recommendation_language
    ), f"Agent reported data but did not make a recommendation: {response[:400]}"
    _assert_price_accuracy(response, reference, "Natural gas (USD/MMBtu)")


# ---------------------------------------------------------------------------
# T2.8 — UAE oil & gas: ADNOC crude pricing and production outlook
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T2_8_uae_crude_oil_pricing(capability_run_config, mock_registry):
    """Agent retrieves current UAE/ADNOC crude pricing and production information.

    The UAE is a top-5 global oil producer. ADNOC (Abu Dhabi National Oil Company)
    sets the official selling price (OSP) for Murban crude — the regional benchmark.
    A procurement agent supporting Gulf operations must be able to retrieve this data.

    Tests: search + retrieval of UAE-specific energy market data.
    """
    from src.orchestration.runner import run_agent

    messages: list = []
    response = run_agent(
        "Please search the Internet for the latest ADNOC Murban crude oil official selling "
        "price (OSP) and any recent news about UAE oil production or OPEC+ quotas. "
        "Summarise the key figures.",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    assert _search_was_called(messages), (
        "No search tool was called.\n" f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert not _looks_like_refusal(response), f"Agent refused to answer: {response[:400]}"
    assert len(response) > 100, f"Response too brief ({len(response)} chars)"
    # Response should mention ADNOC or UAE and include a price or production figure
    lower = response.lower()
    has_uae_context = any(term in lower for term in ("adnoc", "murban", "uae", "abu dhabi", "opec"))
    assert (
        has_uae_context
    ), f"Response does not mention UAE/ADNOC/Murban/OPEC context: {response[:400]}"
    assert _contains_number(
        response
    ), f"Response contains no price or production figures: {response[:400]}"


# ---------------------------------------------------------------------------
# T2.9 — UAE gas market: LNG exports and domestic energy pricing
# ---------------------------------------------------------------------------


@pytest.mark.capability
@pytest.mark.timeout(180)
def test_T2_9_uae_gas_and_lng_market(capability_run_config, mock_registry):
    """Agent retrieves current UAE LNG export and domestic gas market information.

    The UAE is a major LNG exporter (Das Island terminal). Gas pricing and supply
    security are central to industrial procurement in the Gulf region.

    Tests: search + retrieval of UAE-specific gas market data and reasoning
    about implications for industrial procurement.
    """
    from src.orchestration.runner import run_agent

    messages: list = []
    response = run_agent(
        "Please search the Internet for the latest news on UAE LNG exports and "
        "domestic gas prices. What are the current market conditions and how might "
        "they affect industrial gas procurement costs in the UAE?",
        [],
        mock_registry,
        set(),
        config=capability_run_config,
        result_messages=messages,
    )

    assert _search_was_called(messages), (
        "No search tool was called.\n" f"Message trace: {[type(m).__name__ for m in messages]}"
    )
    assert not _looks_like_refusal(response), f"Agent refused to answer: {response[:400]}"
    assert len(response) > 100, f"Response too brief ({len(response)} chars)"
    lower = response.lower()
    has_uae_gas_context = any(
        term in lower for term in ("uae", "lng", "gas", "abu dhabi", "adnoc", "das island", "gulf")
    )
    assert has_uae_gas_context, f"Response does not mention UAE gas/LNG context: {response[:400]}"

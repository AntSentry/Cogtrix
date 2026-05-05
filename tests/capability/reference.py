"""Reference market data for capability test validation.

Fetches live prices from Yahoo Finance via yfinance at test time.
All functions return None on failure so tests degrade gracefully
rather than failing due to a data-feed outage.

Tickers:
    BZ=F   — Brent crude futures    (USD / barrel)
    GC=F   — Gold futures            (USD / troy oz)
    SI=F   — Silver futures          (USD / troy oz)
    EURUSD=X — Euro / US Dollar rate
    AAPL   — Apple Inc. stock        (USD / share)
    NG=F   — Henry Hub natural gas   (USD / MMBtu)
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)


def _fetch(ticker: str) -> float | None:
    try:
        import yfinance as yf

        price = yf.Ticker(ticker).fast_info["last_price"]
        if price and price > 0:
            return float(price)
        return None
    except Exception as exc:
        log.warning("yfinance fetch failed for %s: %s", ticker, exc)
        return None


def crude_oil_usd_per_barrel() -> float | None:
    """Current crude oil price in USD per barrel (Brent preferred, WTI fallback)."""
    return _fetch("BZ=F") or _fetch("CL=F")


def gold_usd_per_troy_oz() -> float | None:
    """Current gold price in USD per troy ounce."""
    return _fetch("GC=F")


def silver_usd_per_troy_oz() -> float | None:
    """Current silver price in USD per troy ounce."""
    return _fetch("SI=F")


def eurusd_rate() -> float | None:
    """Current EUR/USD exchange rate (USD per 1 EUR)."""
    return _fetch("EURUSD=X")


def natural_gas_usd_per_mmbtu() -> float | None:
    """Henry Hub natural gas price (USD/MMBtu) — last official daily close.

    Uses history() instead of fast_info to avoid after-hours NYMEX pricing,
    which can diverge 10-20% from the regular-session close that financial
    news sites and the agent's web searches will report.
    """
    try:
        import yfinance as yf

        hist = yf.Ticker("NG=F").history(period="5d")
        if not hist.empty:
            price = float(hist["Close"].iloc[-1])
            if 0.5 < price < 30.0:  # sanity: Henry Hub is historically $1-$15
                return price
        return None
    except Exception as exc:
        log.warning("yfinance NG=F history fetch failed: %s", exc)
        return None


def within_tolerance(agent_value: float, reference: float, tolerance: float = 0.05) -> bool:
    """Return True if agent_value is within tolerance of reference (default ±5%).

    5% is the maximum acceptable price discrepancy for procurement use cases.
    A larger error would lead to materially wrong purchasing decisions.
    """
    if reference <= 0:
        return False
    return abs(agent_value - reference) / reference <= tolerance

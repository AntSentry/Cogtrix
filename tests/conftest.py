"""Root test configuration — fixtures shared across the entire test suite."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _reset_rate_limit_counters() -> None:
    """Clear in-memory rate-limit counters before every test.

    Prevents inter-test interference: tests that call the login/refresh/acs
    endpoints many times (e.g. module-scoped fixture suites) would otherwise
    accumulate hits across functions and trigger 429 responses unexpectedly.
    """
    try:
        from src.api.rate_limit import reset_rate_limits

        reset_rate_limits()
    except Exception:  # noqa: BLE001
        pass

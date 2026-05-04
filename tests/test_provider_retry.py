"""5xx transient error retry tests for RetryableChatModel.

These tests verify the 5xx retry path in _should_retry() which handles
502 (Bad Gateway), 503 (Service Unavailable), and 504 (Gateway Timeout)
as transient/retryable server errors.

Depends on: PR #694 (RetryableChatModel in src/providers/__init__.py).
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

if TYPE_CHECKING:
    from src.providers import RateLimitError, RetryableChatModel
else:
    try:
        from src.providers import RateLimitError, RetryableChatModel  # noqa: F811
    except ImportError:
        pytest.skip(
            "RateLimitError and RetryableChatModel not yet available (requires PR #694)",
            allow_module_level=True,
        )
        raise  # unreachable — satisfies pyright that names are defined


class TestRetryableChatModel5xx:
    """Tests for 5xx transient server error retry behavior."""

    def test_retries_on_503_and_succeeds(self) -> None:
        """503 Service Unavailable triggers retry, succeeds on next attempt."""
        mock_model = MagicMock()
        error_503 = Exception("503 Service Unavailable")
        error_503.status_code = 503  # type: ignore[attr-defined]

        call_count = 0

        def side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise error_503
            return "success after 503"

        mock_model.invoke = MagicMock(side_effect=side_effect)

        wrapper = RetryableChatModel(mock_model, initial_delay=0.01)
        result = wrapper.invoke("test input")

        assert result == "success after 503"
        assert call_count == 2  # One failure + one success = two calls

    def test_exhausts_retries_on_repeated_502(self) -> None:
        """Repeated 502 Bad Gateway exhausts retries and raises RateLimitError."""
        mock_model = MagicMock()
        error_502 = Exception("502 Bad Gateway")
        error_502.status_code = 502  # type: ignore[attr-defined]

        mock_model.invoke = MagicMock(side_effect=error_502)

        wrapper = RetryableChatModel(mock_model, max_retries=2, initial_delay=0.01)
        with pytest.raises(RateLimitError) as exc_info:
            wrapper.invoke("test input")

        assert "exhausted after 3 attempts" in str(exc_info.value)

    def test_500_not_retried(self) -> None:
        """500 Internal Server Error is NOT retried — permanent, not transient."""
        mock_model = MagicMock()
        error_500 = Exception("500 Internal Server Error")
        error_500.status_code = 500  # type: ignore[attr-defined]

        mock_model.invoke = MagicMock(side_effect=error_500)

        wrapper = RetryableChatModel(mock_model, initial_delay=0.01)
        with pytest.raises(Exception) as exc_info:
            wrapper.invoke("test input")

        assert "500 Internal Server Error" in str(exc_info.value)
        mock_model.invoke.assert_called_once()  # No retries at all

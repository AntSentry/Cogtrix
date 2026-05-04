"""Tests for RetryableChatModel transient-error retry logic."""

from unittest import mock

import pytest

from src.providers import RetryableChatModel


class TestRetryableChatModel:
    """Tests for RetryableChatModel._should_retry() and invoke retry behaviour."""

    # ── _should_retry() unit tests ───────────────────────────────────

    def test_should_retry_503_service_unavailable(self):
        """503 Service Unavailable is retryable."""
        exc = Exception("HTTP 503 Service Unavailable")
        assert RetryableChatModel._should_retry(exc) is True

    def test_should_retry_502_bad_gateway(self):
        """502 Bad Gateway is retryable."""
        exc = Exception("HTTP 502 Bad Gateway")
        assert RetryableChatModel._should_retry(exc) is True

    def test_should_retry_503_code_only(self):
        """Bare 503 in error message is retryable."""
        exc = Exception("Error: status 503")
        assert RetryableChatModel._should_retry(exc) is True

    def test_should_not_retry_500_internal_server_error(self):
        """500 Internal Server Error is NOT retryable."""
        exc = Exception("HTTP 500 Internal Server Error")
        assert RetryableChatModel._should_retry(exc) is False

    def test_should_not_retry_400_bad_request(self):
        """400 Bad Request is NOT retryable (client error)."""
        exc = Exception("HTTP 400 Bad Request")
        assert RetryableChatModel._should_retry(exc) is False

    def test_should_not_retry_401_unauthorized(self):
        """401 Unauthorized is NOT retryable (auth error)."""
        exc = Exception("HTTP 401 Unauthorized")
        assert RetryableChatModel._should_retry(exc) is False

    def test_should_not_retry_403_forbidden(self):
        """403 Forbidden is NOT retryable."""
        exc = Exception("HTTP 403 Forbidden")
        assert RetryableChatModel._should_retry(exc) is False

    def test_should_not_retry_404_not_found(self):
        """404 Not Found is NOT retryable."""
        exc = Exception("HTTP 404 Not Found")
        assert RetryableChatModel._should_retry(exc) is False

    def test_should_not_retry_timeout(self):
        """Timeout errors are NOT retryable (no HTTP status code)."""
        exc = Exception("Request timed out")
        assert RetryableChatModel._should_retry(exc) is False

    def test_should_not_retry_connection_error(self):
        """Connection errors without status codes are NOT retryable."""
        exc = Exception("Connection refused")
        assert RetryableChatModel._should_retry(exc) is False

    # ── Invoke retry behaviour ──────────────────────────────────────

    def test_retries_on_503_transient(self):
        """Model raises 503 twice, then succeeds on 3rd attempt.

        Verifies that RetryableChatModel.invoke() retries transient 503 errors
        and eventually returns the successful response.
        """
        fake_llm = mock.MagicMock()
        fake_llm.invoke.side_effect = [
            Exception("HTTP 503 Service Unavailable"),
            Exception("HTTP 503 Service Unavailable"),
            "success-response",
        ]

        retryable = RetryableChatModel(fake_llm)
        result = retryable.invoke("test input")

        assert result == "success-response"
        assert fake_llm.invoke.call_count == 3

    def test_exhausts_retries_on_502(self):
        """Model raises 502 repeatedly, exhausts all retries, raises last error.

        Verifies that when the underlying model consistently returns 502,
        RetryableChatModel gives up after _MAX_RETRIES attempts and
        propagates the final exception.
        """
        fake_llm = mock.MagicMock()
        error = Exception("HTTP 502 Bad Gateway")
        fake_llm.invoke.side_effect = [error, error, error]

        retryable = RetryableChatModel(fake_llm)

        with pytest.raises(Exception, match="502"):
            retryable.invoke("test input")

        assert fake_llm.invoke.call_count == 3

    def test_500_not_retried(self):
        """Model raises 500 Internal Server Error — NOT retried.

        Verifies that permanent server errors are propagated immediately
        without any retry attempts.
        """
        fake_llm = mock.MagicMock()
        fake_llm.invoke.side_effect = Exception("HTTP 500 Internal Server Error")

        retryable = RetryableChatModel(fake_llm)

        with pytest.raises(Exception, match="500"):
            retryable.invoke("test input")

        # Should only be called ONCE — no retry on 500
        assert fake_llm.invoke.call_count == 1

    def test_retry_respects_max_retries_config(self):
        """Custom _MAX_RETRIES is honoured when set on the instance."""
        fake_llm = mock.MagicMock()
        fake_llm.invoke.side_effect = [
            Exception("HTTP 503"),
            Exception("HTTP 503"),
            Exception("HTTP 503"),
            Exception("HTTP 503"),
            "success",
        ]

        retryable = RetryableChatModel(fake_llm)
        retryable._MAX_RETRIES = 5  # override default of 3

        result = retryable.invoke("test input")
        assert result == "success"
        assert fake_llm.invoke.call_count == 5  # 4 failures + 1 success at 5th attempt

    def test_first_attempt_succeeds_no_retry(self):
        """When the first invoke succeeds, no retry occurs."""
        fake_llm = mock.MagicMock()
        fake_llm.invoke.return_value = "ok"

        retryable = RetryableChatModel(fake_llm)
        result = retryable.invoke("test input")

        assert result == "ok"
        assert fake_llm.invoke.call_count == 1


class TestRetryableChatModelAttributeDelegation:
    """Tests that RetryableChatModel delegates attribute access to the wrapped LLM."""

    def test_delegates_attributes(self):
        """Attribute access on the wrapper reaches the underlying LLM."""
        fake_llm = mock.MagicMock()
        fake_llm.model_name = "gpt-4.1-mini"
        fake_llm.streaming = False

        retryable = RetryableChatModel(fake_llm)

        assert retryable.model_name == "gpt-4.1-mini"
        assert retryable.streaming is False

    def test_delegates_methods(self):
        """Method calls on the wrapper reach the underlying LLM."""
        fake_llm = mock.MagicMock()
        fake_llm.bind_tools.return_value = "bound"

        retryable = RetryableChatModel(fake_llm)
        result = retryable.bind_tools(["tool1", "tool2"])

        fake_llm.bind_tools.assert_called_once_with(["tool1", "tool2"])
        assert result == "bound"

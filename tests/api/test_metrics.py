"""Tests for the Prometheus metrics endpoint.

Coverage:
  - GET /api/v1/metrics returns Prometheus text format.
  - Metrics endpoint requires authentication by default.
  - All 7 expected metric names are present in the output.
  - Request middleware increments request counters with normalized paths.
"""

from __future__ import annotations

import os
from unittest.mock import patch

import jwt
import pytest

pytest.importorskip("fastapi")


# ---------------------------------------------------------------------------
# Pure function tests (no FastAPI required)
# ---------------------------------------------------------------------------
class TestPathNormalization:
    def test_uuid_segment(self):
        """UUID path segments are normalized to {id}."""
        from src.api.routes._metrics_core import _normalize_path

        assert (
            _normalize_path("/api/v1/sessions/123e4567-e89b-12d3-a456-426614174000")
            == "/api/v1/sessions/{id}"
        )

    def test_numeric_segment(self):
        """Numeric path segments are normalized to {id}."""
        from src.api.routes._metrics_core import _normalize_path

        assert _normalize_path("/api/v1/sessions/42") == "/api/v1/sessions/{id}"

    def test_preserves_static_segments(self):
        """Static path segments are preserved."""
        from src.api.routes._metrics_core import _normalize_path

        assert _normalize_path("/api/v1/health") == "/api/v1/health"
        assert _normalize_path("/api/v1/metrics") == "/api/v1/metrics"

    def test_mixed_path(self):
        """Paths with both static and dynamic segments."""
        from src.api.routes._metrics_core import _normalize_path

        assert (
            _normalize_path("/api/v1/sessions/42/messages/123e4567-e89b-12d3-a456-426614174000")
            == "/api/v1/sessions/{id}/messages/{id}"
        )


class TestMetricDefinitions:
    @pytest.fixture(autouse=True)
    def _skip_without_fastapi(self):
        pytest.importorskip("fastapi")

    def test_tool_calls_labels(self):
        """tool_calls_total is defined with the expected labels."""
        from src.api.routes.metrics import TOOL_CALLS_TOTAL

        assert TOOL_CALLS_TOTAL._labelnames == ("tool_name", "status")

    def test_llm_tokens_labels(self):
        """llm_tokens_total is defined with the expected labels."""
        from src.api.routes.metrics import LLM_TOKENS_TOTAL

        assert LLM_TOKENS_TOTAL._labelnames == ("provider", "model")


# ---------------------------------------------------------------------------
# FastAPI-dependent integration tests
# ---------------------------------------------------------------------------
class TestMetricsEndpoint:
    @pytest.fixture(autouse=True)
    def _skip_without_fastapi(self):
        pytest.importorskip("fastapi")

    @staticmethod
    def _make_test_token() -> str:
        """Return a valid JWT for test requests."""
        return jwt.encode(
            {"sub": "test-user-uuid", "role": "admin", "iat": 0},
            os.environ["COGTRIX_JWT_SECRET"],
            algorithm="HS256",
        )

    def test_metrics_requires_auth_by_default(self, client):
        """Metrics endpoint rejects anonymous requests when auth is enabled."""
        response = client.get("/api/v1/metrics")
        assert response.status_code == 401
        assert response.json()["error"]["code"] == "UNAUTHORIZED"

    def test_metrics_contains_all_names(self, client):
        """All 7 defined metrics appear in the Prometheus output."""
        token = self._make_test_token()
        response = client.get("/api/v1/metrics", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        text = response.text

        expected_names = [
            "cogtrix_requests_total",
            "cogtrix_requests_active",
            "cogtrix_request_latency_seconds",
            "cogtrix_sessions_total",
            "cogtrix_tool_calls_total",
            "cogtrix_llm_tokens_total",
            "cogtrix_errors_total",
        ]
        for name in expected_names:
            assert name in text, f"Metric {name} missing from /metrics output"

    def test_request_metrics_incremented(self, client):
        """After making a request, request counters reflect the call."""
        token = self._make_test_token()
        client.get("/api/v1/metrics", headers={"Authorization": f"Bearer {token}"})
        client.get("/api/v1/health")

        response = client.get("/api/v1/metrics", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        text = response.text

        assert 'cogtrix_requests_total{endpoint="/api/v1/health",method="GET"}' in text
        assert "cogtrix_requests_active" in text
        assert "cogtrix_request_latency_seconds_bucket" in text
        assert "cogtrix_request_latency_seconds_count" in text
        assert "cogtrix_request_latency_seconds_sum" in text

    def test_metrics_no_auth_when_disabled(self, client):
        """When COGTRIX_METRICS_AUTH=false, metrics endpoint allows anonymous."""
        from src.api.routes import metrics as _metrics_mod

        with patch.object(_metrics_mod, "_METRICS_AUTH_ENABLED", False):
            response = client.get("/api/v1/metrics")
        assert response.status_code == 200

    def test_error_counter_404(self, client):
        """A 404 response increments the errors_total counter."""
        token = self._make_test_token()
        client.get("/api/v1/metrics", headers={"Authorization": f"Bearer {token}"})
        client.get("/api/v1/does_not_exist")

        response = client.get("/api/v1/metrics", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        text = response.text
        assert 'cogtrix_errors_total{status_code="404"}' in text

    def test_error_counter_500(self, client, app):
        """A handler exception increments the errors_total counter with 500."""
        from fastapi import APIRouter

        router = APIRouter()

        @router.get("/boom")
        def _boom():
            raise RuntimeError("intentional")

        app.include_router(router)
        token = self._make_test_token()
        client.get("/api/v1/metrics", headers={"Authorization": f"Bearer {token}"})
        client.get("/boom")

        response = client.get("/api/v1/metrics", headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 200
        text = response.text
        assert 'cogtrix_errors_total{status_code="500"}' in text

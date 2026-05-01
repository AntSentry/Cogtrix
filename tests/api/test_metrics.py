"""Tests for the Prometheus metrics endpoint.

Coverage:
  - GET /api/v1/metrics returns Prometheus text format.
  - Metrics endpoint requires no authentication.
  - All 7 expected metric names are present in the output.
  - Request middleware increments request counters.
"""

from __future__ import annotations

import os

import pytest

os.environ.setdefault("COGTRIX_JWT_SECRET", "testsecret_mustbe32chars_minimum00")
os.environ.setdefault("COGTRIX_DB_URL", "sqlite+aiosqlite:///:memory:")

pytest.importorskip("fastapi")

from fastapi.testclient import TestClient  # noqa: E402

from src.api.app import app  # noqa: E402


class TestMetricsEndpoint:
    def test_metrics_no_auth(self):
        """Metrics endpoint is accessible without a bearer token."""
        client = TestClient(app)
        response = client.get("/api/v1/metrics")
        assert response.status_code == 200
        assert response.headers["content-type"] == "text/plain; version=0.0.4; charset=utf-8"

    def test_metrics_contains_all_names(self):
        """All 7 defined metrics appear in the Prometheus output."""
        client = TestClient(app)
        response = client.get("/api/v1/metrics")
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

    def test_request_metrics_incremented(self):
        """After making a request, request counters reflect the call."""
        client = TestClient(app)
        # Prime the endpoint
        client.get("/api/v1/metrics")

        # Make a request to a real endpoint (health is cheapest)
        client.get("/api/v1/health")

        # Re-read metrics
        response = client.get("/api/v1/metrics")
        assert response.status_code == 200
        text = response.text

        # requests_total should have at least one observation for GET /api/v1/health
        assert 'cogtrix_requests_total{endpoint="/api/v1/health",method="GET"}' in text
        # requests_active should be present (gauge)
        assert "cogtrix_requests_active" in text
        # latency histogram should be present
        assert "cogtrix_request_latency_seconds_bucket" in text
        assert "cogtrix_request_latency_seconds_count" in text
        assert "cogtrix_request_latency_seconds_sum" in text

    def test_tool_calls_metric_labels(self):
        """tool_calls_total is defined with the expected labels."""
        from src.api.routes.metrics import TOOL_CALLS_TOTAL

        assert TOOL_CALLS_TOTAL._labelnames == ("tool_name", "status")

    def test_llm_tokens_metric_labels(self):
        """llm_tokens_total is defined with the expected labels."""
        from src.api.routes.metrics import LLM_TOKENS_TOTAL

        assert LLM_TOKENS_TOTAL._labelnames == ("provider", "model")

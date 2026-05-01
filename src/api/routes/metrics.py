"""Prometheus metrics endpoint — unauthenticated for in-cluster scrapers.

Defines 7 application metrics and a small ASGI middleware that instruments
request throughput, latency, and errors automatically.

Metrics exposed at ``GET /api/v1/metrics`` in Prometheus text format
(Content-Type: ``text/plain; version=0.0.4``).

Metrics
-------
* ``cogtrix_requests_total`` — Counter (labels: method, endpoint)
* ``cogtrix_requests_active`` — Gauge
* ``cogtrix_request_latency_seconds`` — Histogram (labels: method, endpoint)
* ``cogtrix_sessions_total`` — Counter
* ``cogtrix_tool_calls_total`` — Counter (labels: tool_name, status)
* ``cogtrix_llm_tokens_total`` — Counter (labels: provider, model)
* ``cogtrix_errors_total`` — Counter (labels: status_code)
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response as StarletteResponse

# ---------------------------------------------------------------------------
# Metrics definitions
# ---------------------------------------------------------------------------

REQUESTS_TOTAL = Counter(
    "cogtrix_requests_total",
    "Total HTTP requests",
    ["method", "endpoint"],
)

REQUESTS_ACTIVE = Gauge(
    "cogtrix_requests_active",
    "Currently active HTTP requests",
)

REQUEST_LATENCY = Histogram(
    "cogtrix_request_latency_seconds",
    "HTTP request latency",
    ["method", "endpoint"],
)

SESSIONS_TOTAL = Counter(
    "cogtrix_sessions_total",
    "Total sessions created",
)

TOOL_CALLS_TOTAL = Counter(
    "cogtrix_tool_calls_total",
    "Total tool calls executed",
    ["tool_name", "status"],
)

LLM_TOKENS_TOTAL = Counter(
    "cogtrix_llm_tokens_total",
    "Total LLM tokens consumed",
    ["provider", "model"],
)

ERRORS_TOTAL = Counter(
    "cogtrix_errors_total",
    "Total HTTP error responses",
    ["status_code"],
)

# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/metrics", tags=["Metrics"])


@router.get(
    "",
    summary="Prometheus metrics",
    description=(
        "Returns all application metrics in Prometheus text format. "
        "No authentication required — intended for in-cluster scrapers."
    ),
    response_class=Response,
    responses={200: {"description": "Prometheus text format metrics"}},
)
async def metrics() -> Response:
    """Return Prometheus-formatted metrics.

    Auth: none.
    Content-Type: text/plain; version=0.0.4
    """
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ---------------------------------------------------------------------------
# Middleware — instruments request-level metrics automatically
# ---------------------------------------------------------------------------


class PrometheusMiddleware(BaseHTTPMiddleware):
    """ASGI middleware that counts requests, tracks latency, and records errors."""

    async def dispatch(
        self, request: Request, call_next: RequestResponseEndpoint
    ) -> StarletteResponse:
        # Skip the metrics endpoint itself to avoid recursive noise
        if request.url.path == "/api/v1/metrics":
            return await call_next(request)

        REQUESTS_ACTIVE.inc()
        start = time.perf_counter()
        try:
            response = await call_next(request)
            status = str(response.status_code)
            if response.status_code >= 400:
                ERRORS_TOTAL.labels(status_code=status).inc()
        except Exception:
            ERRORS_TOTAL.labels(status_code="500").inc()
            raise
        finally:
            REQUESTS_ACTIVE.dec()
            duration = time.perf_counter() - start
            REQUEST_LATENCY.labels(method=request.method, endpoint=request.url.path).observe(
                duration
            )
            REQUESTS_TOTAL.labels(method=request.method, endpoint=request.url.path).inc()

        return response

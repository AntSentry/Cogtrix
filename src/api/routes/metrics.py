"""Prometheus metrics endpoint.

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

import os
import time
from typing import Any

from fastapi import APIRouter, Depends, Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response as StarletteResponse

from src.api.routes._metrics_core import _normalize_path

# ---------------------------------------------------------------------------
# Optional auth for metrics endpoint
# ---------------------------------------------------------------------------

_METRICS_AUTH_ENABLED = os.getenv("COGTRIX_METRICS_AUTH", "true").lower() not in (
    "false",
    "0",
    "no",
    "off",
)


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
# FastAPI router and endpoint (lazy import so pure functions stay importable)
# ---------------------------------------------------------------------------

from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from src.api.db.engine import get_db  # noqa: E402

_bearer_scheme = HTTPBearer(auto_error=False)


async def _metrics_auth(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    db: AsyncSession = Depends(get_db),
) -> Any:
    """Per-request auth check for the metrics endpoint.

    Raises 401 when ``_METRICS_AUTH_ENABLED`` is True and no valid bearer
    token is present.  Allows anonymous access when auth is disabled.
    """
    if not _METRICS_AUTH_ENABLED:
        return None
    from src.api.auth import get_current_user

    return await get_current_user(request=request, credentials=credentials, db=db, token=None)


router = APIRouter(prefix="/metrics", tags=["Metrics"])


@router.get(
    "",
    summary="Prometheus metrics",
    description=(
        "Returns all application metrics in Prometheus text format. "
        "Authentication is required by default; set COGTRIX_METRICS_AUTH=false "
        "for in-cluster scrapers that cannot present a bearer token."
    ),
    response_class=Response,
    responses={
        200: {"description": "Prometheus text format metrics"},
        401: {"description": "Authentication required when COGTRIX_METRICS_AUTH is enabled"},
    },
)
async def metrics(_: Any = Depends(_metrics_auth)) -> Response:
    """Return Prometheus-formatted metrics.

    Auth: required by default (override via COGTRIX_METRICS_AUTH env var).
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

        normalized = _normalize_path(request.url.path)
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
            REQUEST_LATENCY.labels(method=request.method, endpoint=normalized).observe(duration)
            REQUESTS_TOTAL.labels(method=request.method, endpoint=normalized).inc()

        return response

"""OpenTelemetry helpers for Cogtrix API and orchestration spans."""

from __future__ import annotations

import logging
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import SERVICE_NAME, Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

log = logging.getLogger("cogtrix.telemetry")


def _normalize_attribute_value(value: Any) -> Any:
    """Return a span-attribute-safe value."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, (list, tuple)):
        normalized: list[Any] = []
        for item in value:
            normalized.append(_normalize_attribute_value(item))
        return normalized
    return str(value)


def setup_telemetry(service_name: str, otlp_endpoint: str | None) -> bool:
    """Configure OTLP tracing if an endpoint is provided.

    Returns True when tracing is enabled, False when no endpoint was supplied
    or initialization failed. The no-op path keeps development overhead near
    zero when tracing is not configured.
    """
    if not otlp_endpoint:
        return False

    try:
        resource = Resource.create({SERVICE_NAME: service_name})
        provider = TracerProvider(resource=resource)
        exporter = OTLPSpanExporter(endpoint=otlp_endpoint)
        provider.add_span_processor(BatchSpanProcessor(exporter))
        trace.set_tracer_provider(provider)
        return True
    except Exception as exc:  # pragma: no cover - defensive startup path
        log.warning("OpenTelemetry initialization failed: %s", exc)
        return False


@contextmanager
def start_span(
    tracer_name: str,
    span_name: str,
    *,
    attributes: Mapping[str, Any] | None = None,
) -> Generator[Any]:
    """Start a span with normalized attributes."""
    tracer = trace.get_tracer(tracer_name)
    with tracer.start_as_current_span(span_name) as span:
        if attributes:
            for key, value in attributes.items():
                normalized = _normalize_attribute_value(value)
                if normalized is not None:
                    span.set_attribute(key, normalized)
        yield span

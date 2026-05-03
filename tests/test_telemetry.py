from __future__ import annotations

from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter


def test_setup_telemetry_noop_when_endpoint_missing(monkeypatch):
    from src.observability.tracing import setup_tracing

    set_provider_calls: list[object] = []
    monkeypatch.setattr(
        "src.observability.tracing.trace.set_tracer_provider",
        lambda provider: set_provider_calls.append(provider),
    )

    assert setup_tracing("cogtrix", None) is False
    assert set_provider_calls == []


def test_start_span_records_attributes(monkeypatch):
    from src.observability.tracing import start_span

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("tests.telemetry")

    monkeypatch.setattr("src.observability.tracing.trace.get_tracer", lambda name: tracer)

    with start_span(
        "tests.telemetry",
        attributes={
            "llm.provider": "openai",
            "llm.model": "gpt-4.1-mini",
            "llm.tokens_input": 123,
            "llm.tokens_output": 45,
        },
    ):
        pass

    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.name == "tests.telemetry"
    assert span.attributes["llm.provider"] == "openai"
    assert span.attributes["llm.model"] == "gpt-4.1-mini"
    # Attribute values are normalized to strings by OpenTelemetry
    assert span.attributes["llm.tokens_input"] == "123"
    assert span.attributes["llm.tokens_output"] == "45"


def test_create_app_instruments_fastapi_when_otel_enabled(monkeypatch, tmp_path):
    monkeypatch.setenv("COGTRIX_DATA_DIR", str(tmp_path / "cogtrix-data"))
    from src.api import app as app_module

    calls: list[object] = []
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "cogtrix-test")
    monkeypatch.setattr(app_module, "setup_telemetry", lambda service_name, endpoint: True)
    monkeypatch.setattr(
        app_module.FastAPIInstrumentor,
        "instrument_app",
        lambda self, app: calls.append(app),
    )

    app = app_module.create_app()

    assert calls == [app]

"""Public operation and tracing contracts."""

import asyncio
import json
import logging

import pytest
from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from observability_sdk import InMemorySink, JsonlSink, Observability, Telemetry


@pytest.mark.asyncio
async def test_context_isolation_and_safe_exit_after_cancellation_and_errors():
    memory = InMemorySink()
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracer = provider.get_tracer("test")
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader])
    telemetry = Telemetry(tracer=tracer, meter=meter.get_meter("test"))
    with Observability(sinks=[memory], telemetry=telemetry) as obs:

        async def main(run_id, err):
            rec = obs.bind(run_id=run_id)
            assert not rec.trace_headers()
            with pytest.raises(type(err)):
                await fail(rec, err)
            assert not rec.trace_headers()

        async def fail(rec, err):
            with rec.operation("run", args="private") as child:
                await asyncio.sleep(0)
                ctx = TraceContextTextMapPropagator().extract(child.trace_headers())
                with tracer.start_as_current_span("remote", context=ctx):
                    child.event("remote.event", authorization="private")
                raise err

        await asyncio.gather(
            main("A", ValueError("private")), main("B", asyncio.CancelledError("private"))
        )
    obs.close()
    assert not trace.get_current_span().is_recording()
    records = memory.events
    assert len(records) == 6
    assert {r["outcome"] for r in records if r["event"] == "run.end"} == {"error", "cancelled"}
    for run in ["A", "B"]:
        seq = [r for r in records if r["run_id"] == run]
        assert [x["event"] for x in seq] == ["run.start", "remote.event", "run.end"]
        assert len({x["trace_id"] for x in seq}) == 1
        assert seq[-1]["duration_s"] >= 0
    assert records[0]["trace_id"] != records[1]["trace_id"]
    spans = exporter.get_finished_spans()
    assert len(spans) == 4
    for remote in [s for s in spans if s.name == "remote"]:
        assert remote.parent.is_remote
        assert any(remote.parent.span_id == s.context.span_id for s in spans if s.name == "run")
    assert "private" not in json.dumps(records)
    assert "private" not in str([s.to_json() for s in spans])
    metrics = reader.get_metrics_data()
    assert metrics
    assert "run_id" not in str(metrics)
    meter.shutdown()
    provider.shutdown()


def test_sink_failure_is_reported_without_repeating_business_operation(tmp_path, caplog):
    memory = InMemorySink()
    with Observability(sinks=[JsonlSink(tmp_path), memory]) as obs:
        with caplog.at_level(logging.WARNING):
            obs.bind().event("requested")
        assert obs.failures == 1
    assert len(memory.events) == 1
    assert "diagnostic output unavailable" in caplog.text


def test_from_env_is_opt_in_and_disabled_is_offline(monkeypatch):
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    with (
        Observability(telemetry=Telemetry.from_env("unit")) as runtime,
        runtime.bind(run_id="A").operation("run") as ctx,
    ):
        assert not ctx.trace_headers()


def test_exporter_failure_does_not_interrupt_local_recording(tmp_path, caplog):
    from opentelemetry.sdk.trace.export import SpanExporter

    class BrokenExporter(SpanExporter):
        def export(self, spans):
            raise ConnectionError("offline")

    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(BrokenExporter()))
    path = tmp_path / "events.jsonl"
    with (
        Observability(
            sinks=[JsonlSink(path)], telemetry=Telemetry(tracer=provider.get_tracer("guarded"))
        ) as obs,
        obs.bind(run_id="task").operation("agent") as rec,
    ):
        rec.event("gate.decision", decision="deny")
    provider.shutdown()
    assert "offline" in caplog.text
    assert [json.loads(line)["event"] for line in path.read_text().splitlines()] == [
        "agent.start",
        "gate.decision",
        "agent.end",
    ]


def test_tracer_failing_during_start_does_not_cancel_business_recording():
    from opentelemetry.trace import NoOpTracer

    class FailingTracer(NoOpTracer):
        def start_as_current_span(self, *args, **kwargs):
            raise RuntimeError("unavailable")

    sink = InMemorySink()
    with (
        Observability(sinks=[sink], telemetry=Telemetry(tracer=FailingTracer())) as obs,
        obs.bind(run_id="x").operation("agent") as rec,
    ):
        rec.event("once")
    assert [r["event"] for r in sink.events] == ["agent.start", "once", "agent.end"]
    assert obs.failures == 1

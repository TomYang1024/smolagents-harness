"""A1, A2. Observe audit using its public read interface."""

from guarded_harness.state_store import Run, StateStore


def test_audit_survives_new_process_handle(tmp_path):
    store = StateStore(tmp_path)
    run = Run(root=str(tmp_path), task="q", kind="understand")
    store.save(run, "gate", rule="INVALID_ARGUMENTS", decision="deny", toolCallId="tool1")
    before = store.audit(run.run_id)
    assert before[0]["actor"] == "harness"
    store.save(run, "pause")
    rows = StateStore(tmp_path).audit(run.run_id)
    assert rows[:-1] == before
    assert rows[0]["toolCallId"] == "tool1"


def test_failed_gateway_span_is_error(tmp_path, monkeypatch):
    from observability_sdk import InMemorySink, Observability

    from guarded_harness.harness import Harness

    monkeypatch.delenv("HARNESS_GATEWAY_TOKEN", raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    sink = InMemorySink()
    with Observability(sinks=[sink]) as obs, Harness(tmp_path / "state", observability=obs) as h:
        r = h.start(repo, "q", "understand", {"model": "foo"})
    assert r.state == "FAILED"
    assert next(e for e in sink.events if e["event"] == "model.request.end")["outcome"] == "error"


def test_jsonl_sink_failure_does_not_disable_audit(tmp_path, caplog):
    from observability_sdk import JsonlSink, Observability

    from guarded_harness.harness import Harness

    repo = tmp_path / "repo"
    repo.mkdir()
    with (
        Observability(sinks=[JsonlSink(repo)]) as obs,
        Harness(tmp_path / "state", observability=obs) as h,
    ):
        r = h.start(repo, "q", "understand", {}, [{"content": "no evidence"}])
        assert obs.failures > 0
        assert "diagnostic output unavailable" in caplog.text
        assert any(e.get("rule") == "MISSING_EVIDENCE" for e in h.store.audit(r.run_id))


def test_langfuse_pause_has_safe_inputs_and_outputs(tmp_path):
    import json

    from observability_sdk import Observability, Telemetry
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from guarded_harness.harness import Harness

    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    fn = {
        "name": "write_file",
        "arguments": json.dumps({"path": "src/app.py", "content": "PRIVATE_SOURCE"}),
    }
    msg = {"tool_calls": [{"id": "tool-a", "function": fn}], "reasoning_content": "PRIVATE_REASON"}
    with (
        Observability(telemetry=Telemetry(tracer=provider.get_tracer("test"))) as obs,
        Harness(tmp_path / "state", observability=obs) as app,
    ):
        run = app.start(repo, "PRIVATE_TASK", "repair", {}, [msg])
        assert run.state == "WAITING_APPROVAL"
        app.control(run.run_id, "reject", run.pending["action_id"], "PRIVATE_NOTE")
    spans = {s.name: s for s in exporter.get_finished_spans()}
    provider.shutdown()
    root = spans["harness.run"].attributes
    assert json.loads(root["langfuse.trace.input"])["kind"] == "repair"
    assert json.loads(root["langfuse.trace.output"])["state"] == "WAITING_APPROVAL"
    for name in (
        "harness.create",
        "harness.run",
        "model.request",
        "tool.dispatch",
        "operator.reject",
    ):
        attrs = spans[name].attributes
        assert json.loads(attrs["langfuse.observation.input"])
        assert json.loads(attrs["langfuse.observation.output"])
        assert "PRIVATE_" not in spans[name].to_json()
    tool = spans["tool.dispatch"].attributes
    assert json.loads(tool["langfuse.observation.output"])["decision"] == "wait"
    assert json.loads(tool["langfuse.observation.input"])["tool"] == "write_file"

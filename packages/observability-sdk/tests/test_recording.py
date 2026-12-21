"""Behavioral tests for event recording through SDK interfaces."""

import json

from observability_sdk import InMemorySink, JsonlSink, Observability


def test_recording_reuses_context_and_masks_content_before_every_sink(tmp_path):
    path = tmp_path / "logs" / "events.jsonl"
    memory = InMemorySink()
    detail = {"items": [{"authorization": "private", "inner": ["Bearer privatevalue"]}]}
    with Observability(sinks=[memory, JsonlSink(path)]) as obs:
        scope = obs.bind(run_id="demo")
        scope.bind(action_id="one").event("action", detail=detail, prompt="private")
        scope.event("done", status="完成")
    with Observability(sinks=[memory, JsonlSink(path)]) as obs:
        obs.bind(run_id="second").event("started")
    data = path.read_text(encoding="utf8")
    rows = [json.loads(line) for line in data.splitlines()]
    assert rows == memory.events
    assert [x["run_id"] for x in rows] == ["demo", "demo", "second"]
    assert rows[0]["action_id"] == "one"
    assert "action_id" not in rows[1]
    assert "private" not in data
    assert "完成" in data
    assert detail["items"][0]["authorization"] == "private"


def test_short_credentials_and_embedded_bodies_are_hidden():
    memory = InMemorySink()
    with Observability(sinks=[memory]) as obs:
        obs.bind(run_id="ok").event(
            "demo",
            data=["Bearer abc", {"apiKey": "hidden", "body": "untrusted"}],
            details='{"access_token":"unknown"}',
            raw_input="RAW_PROMPT",
            clientSecret="example",
        )
    data = json.dumps(memory.events)
    for sentinel in ["abc", "hidden", "untrusted", "unknown", "RAW_PROMPT", "example"]:
        assert sentinel not in data


def test_direct_append_failure_is_visible_and_closed_session_rejects_writes(tmp_path):
    import pytest

    sink = JsonlSink(tmp_path)
    with pytest.raises(IsADirectoryError):
        sink.write({"event": "must_publish"})
    with Observability() as obs:
        rec = obs.bind()
    with pytest.raises(RuntimeError, match="closed"):
        rec.event("after.close")


def test_uuid4_correlation_ids_survive_numeric_runs_while_free_text_stays_masked():
    identifier = "4fd65552aad04832bd37117185613760"
    sink = InMemorySink()
    with Observability(sinks=[sink]) as obs:
        obs.bind(run_id=identifier, request_id=identifier).event(
            "gate", action_id=identifier, note=identifier, other_id="4111111111111111"
        )
    event = sink.events[0]
    for key in ("run_id", "request_id", "action_id"):
        assert event[key] == identifier
    assert identifier not in event["note"]
    assert "4111111111111111" not in event["other_id"]

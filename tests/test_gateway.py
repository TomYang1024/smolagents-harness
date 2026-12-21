"""Test the public decision boundary with captured HTTP and no external service."""

import json

import pytest
import requests

from guarded_harness.model import ModelError, decide


def _turn(**overrides):
    return decide(
        [{"role": "user", "content": "Read and explain the function."}],
        model="example",
        run_id="run-1",
        request_id="req-1",
        timeout=1.5,
        trace_headers={},
        **overrides,
    )


def _call(name, arguments, call_id="call-1"):
    return {
        "type": "function",
        "id": call_id,
        "function": {"name": name, "arguments": arguments},
    }


def test_fake_preserves_order_repeated_ids_and_unparsed_arguments(tmp_path, capsys):
    target = tmp_path / "untouched.py"
    message = {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            _call("write_file", f'{{ "path": "{target}", "content": "test value" }}'),
            _call("read_file", "invalid-json"),
            _call("final_answer", '{"answer":"unverified"}', "call-3"),
        ],
    }
    result, tokens = _turn(fake=message)
    assert result == message
    assert tokens is None
    assert not target.exists()
    assert capsys.readouterr() == ("", "")


@pytest.fixture
def gateway(monkeypatch):
    monkeypatch.delenv("HARNESS_GATEWAY_URL", raising=False)
    monkeypatch.setenv("HARNESS_GATEWAY_TOKEN", "synthetic-key")
    requests_sent = []
    replies: list = []

    def send(self, request, **kwargs):
        requests_sent.append((request, kwargs))
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        status, payload, *echo = reply
        response = requests.Response()
        response.request = request
        response.url = request.url
        response.status_code = status
        response._content_consumed = True
        response._content = json.dumps(payload).encode()
        response.headers["X-Request-ID"] = echo[0] if echo else request.headers["X-Request-ID"]
        if status == 307:
            response.headers["Location"] = "https://unexpected.invalid/"
        return response

    monkeypatch.setattr(requests.adapters.HTTPAdapter, "send", send)
    return requests_sent, replies


def test_gateway_turn_and_tool_result_share_session_but_not_request_id(gateway):
    requests_sent, replies = gateway
    message = {
        "role": "assistant",
        "content": None,
        "reasoning_content": "private context",
        "tool_calls": [_call("read_file", '{"path":"src/tax.py"}')],
    }
    replies.extend(
        [
            (
                200,
                {
                    "model": "actual",
                    "choices": [{"message": message, "finish_reason": "tool_calls"}],
                    "usage": {"total_tokens": 17},
                },
            ),
            (
                200,
                {"choices": [{"message": {"role": "assistant", "content": "done"}}], "usage": None},
            ),
        ]
    )
    info: dict = {}
    proposal, tokens = _turn(metadata=info)
    assert proposal == message and tokens == 17
    assert info["model"] == "actual" and info["finish_reason"] == "tool_calls"
    assert info["http_status"] == 200
    history = [
        {"role": "user", "content": "Read and explain the function."},
        proposal,
        {"role": "tool", "tool_call_id": "call-1", "content": "success"},
    ]
    result, tokens = decide(
        history,
        model="example",
        run_id="run-1",
        request_id="req-2",
        timeout=1.5,
        trace_headers={"traceparent": "trace", "Authorization": "ignore"},
    )
    assert result["content"] == "done"
    assert tokens is None
    assert len(requests_sent) == 2
    for i, (request, kwargs) in enumerate(requests_sent, 1):
        assert request.url == "http://127.0.0.1:28080/v1/chat/completions"
        assert request.method == "POST"
        assert request.headers["X-Request-ID"] == f"req-{i}"
        assert request.headers["X-Session-Id"] == "run-1"
        assert request.headers["Authorization"] == "Bearer synthetic-key"
        assert kwargs["timeout"] == 1.5
        payload = json.loads(request.body)
        assert payload["model"] == "example"
        assert {tool["function"]["name"] for tool in payload["tools"]} == {
            "list_files",
            "read_file",
            "write_file",
            "run_test",
            "final_answer",
        }
    assert requests_sent[-1][0].headers["traceparent"] == "trace"
    assert json.loads(requests_sent[-1][0].body)["messages"] == history


@pytest.mark.parametrize(
    ("reply", "expected_code"),
    [
        ((401, {"error": {"message": "sensitive-value"}}), "GATEWAY_HTTP_401"),
        ((307, {}), "GATEWAY_HTTP_307"),
        ((200, {"choices": []}), "GATEWAY_RESPONSE"),
        (requests.Timeout("sensitive-value"), "GATEWAY_TIMEOUT"),
        (requests.ConnectionError("sensitive-value"), "GATEWAY_CONNECTION"),
    ],
)
def test_gateway_failure_is_safe_and_does_not_retry(gateway, reply, expected_code, capsys):
    sent, replies = gateway
    replies.append(reply)
    with pytest.raises(ModelError) as error:
        _turn()
    assert error.value.code == expected_code and str(error.value) == expected_code
    assert len(sent) == 1
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "https://host.invalid/other",
        "https://user:pw@host.invalid",
        "origin",
        "file:///tmp/input",
    ],
)
def test_bad_gateway_configuration_cannot_fall_back(gateway, monkeypatch, origin):
    monkeypatch.setenv("HARNESS_GATEWAY_URL", origin)
    with pytest.raises(ModelError, match="GATEWAY_CONFIG"):
        _turn()
    assert not gateway[0]


@pytest.mark.parametrize(
    "fake",
    [
        {},
        {"role": "tool", "content": "test"},
        {"tool_calls": [None]},
        {"tool_calls": True},
        {"tool_calls": [{"id": "id", "function": {"name": "read_file", "arguments": {}}}]},
    ],
)
def test_corrupt_proposal_is_not_executable(fake):
    with pytest.raises(ModelError, match="GATEWAY_RESPONSE"):
        _turn(fake=fake)


def test_gateway_requires_explicit_token(gateway, monkeypatch):
    monkeypatch.delenv("HARNESS_GATEWAY_TOKEN")
    with pytest.raises(ModelError, match="GATEWAY_CONFIG"):
        _turn()
    assert gateway[0] == []


def test_gateway_requires_matching_response_id(gateway, monkeypatch):
    sent, replies = gateway
    monkeypatch.setenv("HARNESS_GATEWAY_URL", "https://example.invalid/")
    body = {"choices": [{"message": {"content": "ok"}}]}
    replies.extend([(200, body, "req-1, req-1"), (200, body, "req-1, unknown")])
    assert _turn()[0]["content"] == "ok"
    assert sent[0][0].url == "https://example.invalid/v1/chat/completions"
    with pytest.raises(ModelError, match="GATEWAY_REQUEST_ID"):
        _turn()


def test_truncated_message_never_begins_a_write(gateway):
    _, replies = gateway
    message = {"tool_calls": [_call("write_file", '{"path":"x.py","content":"partial"}')]}
    replies.append((200, {"choices": [{"message": message, "finish_reason": "length"}]}))
    with pytest.raises(ModelError, match="GATEWAY_INCOMPLETE"):
        _turn()


def test_gateway_loop_maps_outputs_and_trace_context(gateway, tmp_path):
    from observability_sdk import InMemorySink, Observability, Telemetry
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from guarded_harness.harness import Harness

    requests_sent, replies = gateway
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "f.py").write_text("PRIVATE_FIXTURE = 5")
    for c in [
        _call("read_file", json.dumps({"path": "f.py"}), "call-91"),
        _call(
            "final_answer",
            json.dumps({"answer": "5", "references": [{"path": "f.py", "line": 1}]}),
            "call-92",
        ),
    ]:
        replies.append(
            (
                200,
                {
                    "choices": [
                        {
                            "message": {"role": "assistant", "tool_calls": [c]},
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"total_tokens": 7},
                },
            )
        )
    sink = InMemorySink()
    with (
        Observability(sinks=[sink], telemetry=Telemetry(tracer=provider.get_tracer("test"))) as obs,
        Harness(tmp_path / "state", observability=obs) as app,
    ):
        r = app.start(repo, "what?", "understand", {"model": "test"})
        assert r.state == "COMPLETED"
        assert r.used["tokens"] == 14 and not r.unknown
    assert len(requests_sent) == 2
    first, second = (req for req, _ in requests_sent)
    assert first.headers["X-Session-Id"] == second.headers["X-Session-Id"] == r.run_id
    assert first.headers["X-Request-ID"] != second.headers["X-Request-ID"]
    assert first.headers["traceparent"].split("-")[1] == second.headers["traceparent"].split("-")[1]
    tool = json.loads(second.body)["messages"][-1]
    assert tool["tool_call_id"] == "call-91" and "PRIVATE_FIXTURE" in tool["content"]
    assert "PRIVATE_FIXTURE" not in json.dumps(sink.events)
    spans = exporter.get_finished_spans()
    assert sum(s.name == "model.request" for s in spans) == 2
    assert all("PRIVATE_FIXTURE" not in s.to_json() for s in spans)
    provider.shutdown()


def test_per_request_usage_breakdown_is_not_double_counted(gateway, tmp_path):
    from guarded_harness.harness import Harness
    from guarded_harness.trace_io import run_result

    _, replies = gateway
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "sample.py").write_text("price = 7")
    for call, prompt, completion, cached, reasoning in [
        (_call("read_file", '{"path":"sample.py"}'), 701, 49, 512, 10),
        (
            _call("final_answer", '{"answer":"7","references":[{"path":"sample.py","line":1}]}'),
            803,
            92,
            640,
            24,
        ),
    ]:
        replies.append(
            (
                200,
                {
                    "choices": [
                        {
                            "message": {"role": "assistant", "tool_calls": [call]},
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": prompt,
                        "completion_tokens": completion,
                        "total_tokens": prompt + completion,
                        "prompt_tokens_details": {"cached_tokens": cached},
                        "completion_tokens_details": {"reasoning_tokens": reasoning},
                    },
                },
            )
        )
    with Harness(tmp_path / "store") as app:
        r = app.start(repo, "q", "understand", {"model": "test"})
        assert r.state == "COMPLETED"
        totals = r.summary()["token_usage"]
        assert totals == {
            "input_tokens": 1504,
            "output_tokens": 141,
            "cached_input_tokens": 1152,
            "reasoning_tokens": 34,
            "total_tokens": 1645,
            "cache_hit_pct": 76.60,
            "cache_miss_pct": 23.40,
            "uncached_input_tokens": 352,
            "requests": 2,
            "unknown_requests": 0,
        }
        assert app.store.load(r.run_id).summary()["token_usage"] == totals
        assert run_result(r)["token_usage"] == totals
        assert r.used["tokens"] == 1645
        assert [
            e["reasoning_tokens"] for e in app.store.audit(r.run_id) if e["event"] == "model.result"
        ] == [10, 24]


def test_partial_usage_keeps_unknowns_and_ignores_invalid_counts(gateway, tmp_path):
    from guarded_harness.harness import Harness

    _, replies = gateway
    repo = tmp_path / "repo"
    repo.mkdir()
    for usage in [
        {
            "prompt_tokens": 11,
            "completion_tokens": 2,
            "prompt_tokens_details": {"cached_tokens": 0},
        },
        {"total_tokens": False, "completion_tokens": -1},
        None,
    ]:
        replies.append(
            (200, {"choices": [{"message": {"content": "not verified"}}], "usage": usage})
        )
    with Harness(tmp_path / "state") as h:
        r = h.start(repo, "q", "understand", {"model": "test", "limits": {"rounds": 3}})
        assert r.used["tokens"] == 13
        assert r.token_usage()["total_tokens"] is None
        assert r.token_usage()["input_tokens"] is None
        assert r.token_usage()["unknown_requests"] == 2
        assert r.summary()["remaining"]["tokens"] is None
        assert len(r.usage_by_request) == 3


def test_incomplete_generation_still_consumes_tokens(gateway, tmp_path):
    from guarded_harness.harness import Harness

    _, replies = gateway
    repo = tmp_path / "repo"
    repo.mkdir()
    replies.append(
        (
            200,
            {
                "choices": [{"message": {"content": "cut"}, "finish_reason": "length"}],
                "usage": {"prompt_tokens": 8, "completion_tokens": 10, "total_tokens": 18},
            },
        )
    )
    with Harness(tmp_path / "state") as app:
        run = app.start(repo, "q", "understand", {"model": "test"})
        assert run.state == "FAILED"
        assert run.token_usage()["total_tokens"] == 18
        assert run.token_usage()["unknown_requests"] == 0
        assert run.token_usage()["reasoning_tokens"] is None


@pytest.mark.parametrize(
    "inputs,cached,expected",
    [(0, 0, None), (5, 6, None), (7, None, None), (5, 0, 0.0), (10, 8, 80.0)],
)
def test_cache_hit_rate_boundaries(inputs, cached, expected):
    from guarded_harness.state_store import Run

    r = Run(".", "q", "understand")
    r.request_id = "r1"
    r.used["requests"] = 1
    r.unknown.append("r1")
    r.record_usage(inputs, {"input_tokens": inputs, "cached_input_tokens": cached})
    assert r.summary()["token_usage"]["cache_hit_pct"] == expected

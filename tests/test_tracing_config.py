"""Only synthetic local inputs are used. No service credentials are read."""

import base64
import os
import stat

import pytest

from scripts.tracing_config import configure, parse_key


def test_accept_assignments_or_raw_keys(tmp_path):
    dest = tmp_path / "settings"
    configure(dest, 'export LANGFUSE_PUBLIC_KEY="pk-lf-local"', "Secret Key: 'sk-lf-unit'")
    assert (
        dest.read_text().strip().split("Basic ")[1]
        == base64.b64encode(b"pk-lf-local:sk-lf-unit").decode()
    )
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600
    assert parse_key("  pk-lf-123  ", "public") == "pk-lf-123"


@pytest.mark.parametrize("bad", ["pk-lf-other", "sk-lf-••••", "sk-lf-...ab", "wrong", ""])
def test_reject_incorrect_key_without_echo_or_overwrite(tmp_path, bad):
    target = tmp_path / "settings"
    target.write_text("unchanged")
    with pytest.raises(ValueError, match="Secret Key") as error:
        configure(target, "pk-lf-local", bad)
    if bad:
        assert bad not in str(error.value)
    assert target.read_text() == "unchanged"


def test_reversed_pair_uses_prefixes(tmp_path):
    dest = tmp_path / "settings"
    configure(dest, "sk-lf-unit", "pk-lf-local")
    assert base64.b64decode(dest.read_text().split("Basic ")[1]) == b"pk-lf-local:sk-lf-unit"


def test_local_endpoint_is_opt_in_and_never_overrides_explicit_settings(tmp_path, monkeypatch):
    from guarded_harness.cli import configure_local_tracing

    key = "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"
    for k in (key, "OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_SDK_DISABLED", "OTEL_TRACES_EXPORTER"):
        monkeypatch.delenv(k, raising=False)
    marker = tmp_path / "enabled"
    configure_local_tracing(marker)
    assert not os.getenv(key)
    marker.touch()
    configure_local_tracing(marker)
    assert os.getenv(key) == "http://127.0.0.1:14317"
    monkeypatch.delenv(key)
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    configure_local_tracing(marker)
    assert not os.getenv(key)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT")
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    configure_local_tracing(marker)
    assert not os.getenv(key)


def test_probe_rejects_incomplete_wrong_or_unrelated_traces():
    from scripts.trace_probe import verify_trace

    run = {"run_id": "abc"}
    items = [
        dict(
            type="SPAN",
            name=name,
            input={"type": "probe"},
            output={"state": "ok"},
            metadata={"attributes": {"request_id": "req1"}},
        )
        for name in ("harness.run", "model.request", "tool.dispatch")
    ]
    record = dict(
        id="trace",
        name="harness.run",
        input={"run_id": "abc", "model_type": "gateway"},
        output={"state": "COMPLETED"},
        observations=items,
    )
    assert not verify_trace(record, run, "trace", {"req1"}, True)
    items.append(
        dict(
            type="GENERATION", name="model", metadata={"attributes": {"app.llm.request_id": "req1"}}
        )
    )
    # An ID-matched generation without input/output used to pass verification.
    assert not verify_trace(record, run, "trace", {"req1"}, True)
    items[-1].update(input={"model": "test"}, output={"outcome": "success"})
    assert not verify_trace(record, run, "trace", {"req1"}, True)
    usage = {
        "input_tokens": 701,
        "output_tokens": 49,
        "cached_input_tokens": 512,
        "reasoning_tokens": 10,
        "total_tokens": 750,
    }
    items[1]["output"].update(usage)
    items[-1]["output"].update(usage)
    items[-1]["usage"] = {"input": 701, "output": 49, "total": 760}
    run["token_usage"] = record["output"]["token_usage"] = usage
    assert not verify_trace(record, run, "trace", {"req1"}, True)
    items[-1]["usage"]["total"] = 750
    assert verify_trace(record, run, "trace", {"req1"}, True)
    items.append(dict(type="SPAN", name="POST", input={"method": "POST"}, output=None))
    assert not verify_trace(record, run, "trace", {"req1"}, True)
    items[-1]["output"] = {"status": 200}
    assert verify_trace(record, run, "trace", {"req1"}, True)
    assert not verify_trace(record, run, "trace", {"req2"}, True)
    assert not verify_trace(record, run, "earlier-trace", {"req1"}, True)
    assert not verify_trace(record, {"run_id": "wrong"}, "trace", {"req1"}, True)
    assert not verify_trace(record, run, "trace", {"req1"}, False)
    items[2]["output"] = None
    assert not verify_trace(record, run, "trace", {"req1"}, True)


def test_history_token_report_distinguishes_billing_from_subcounts():
    from scripts.trace_usage import token_report

    result = token_report(
        {
            "observations": [
                {"type": "SPAN", "name": "model.request", "output": {"total_tokens": 750}},
                {
                    "type": "GENERATION",
                    "usage": {"input": 701, "output": 49, "total": 760},
                    "usageDetails": {
                        "input": 189,
                        "input_cached_tokens": 512,
                        "output": 49,
                        "reasoning.output_tokens": 10,
                        "total": 760,
                    },
                },
                {
                    "type": "GENERATION",
                    "usage": {"input": 803, "output": 92, "total": 895},
                    "output": {
                        "cached_input_tokens": 640,
                        "reasoning_tokens": 24,
                        "total_tokens": 895,
                    },
                },
            ]
        }
    )
    assert result["total_tokens"] == 1645
    assert result["input_tokens"] == 1504 and result["output_tokens"] == 141
    assert result["cached_input_tokens"] == 1152 and result["reasoning_tokens"] == 34
    assert result["langfuse_total"] == 1655
    assert result["cache_hit_pct"] == 76.60
    assert result["uncached_input_tokens"] == 352
    assert token_report({"observations": []})["total_tokens"] is None

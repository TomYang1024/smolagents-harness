"""在独立进程中验证写入已生效但结果尚未提交时的恢复行为。

模型和操作员决定由脚本提供。文件写入、进程退出和 pytest 均实际执行。
指定 --otlp-dir 时保存原始 OTLP 数据，未指定时沿用 SDK 的环境配置。
"""

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import tempfile
import tomllib
from contextlib import ExitStack
from pathlib import Path
from typing import Any
from unittest.mock import patch

from demo import BEFORE, ROOT, TEST, script

from guarded_harness.harness import Harness
from guarded_harness.sandbox import Sandbox


def phase(work: Path, stage: str, transport: Path | None) -> None:
    """在一个临时工作进程中执行 stage 指定的步骤，共用 work 下的状态库。

    crash 阶段在写入生效后立即退出，其余阶段保存状态摘要。
    传入 transport 目录时只保存已结束的 Span，崩溃时未关闭的 Span 不会导出。
    """
    home = work / "state"
    repo = work / "repo"
    with ExitStack() as stack:
        obs = None
        if transport is not None:
            from observability_sdk import JsonlSink, Observability, Telemetry
            from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import SimpleSpanProcessor
            from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

            provider = TracerProvider(resource=Resource.create({"service.name": "guarded-harness"}))
            exporter = InMemorySpanExporter()
            provider.add_span_processor(SimpleSpanProcessor(exporter))
            stack.callback(provider.shutdown)
            obs = stack.enter_context(
                Observability(
                    sinks=[JsonlSink(home / "events.jsonl")],
                    telemetry=Telemetry(tracer=provider.get_tracer("guarded_harness")),
                )
            )
        app = stack.enter_context(Harness(home, observability=obs))
        if stage == "start":
            cfg = tomllib.loads((ROOT / "examples/repair.toml").read_text())
            messages = script()
            # 只保留最终修复，便于验证故障前后仅发生一次写入。
            run = app.start(
                repo,
                "Verify recovery after an interrupted write",
                "repair",
                cfg,
                messages[:3] + messages[6:],
            )
            (work / "rid").write_text(run.run_id)
        else:
            rid = (work / "rid").read_text()
            info = app.inspect(rid)
            if stage == "approve":
                assert info["path"] == "src/price.py" and info["state"] == "WAITING_APPROVAL"
                assert info["diff"] and (repo / "src/price.py").read_text() == BEFORE
                run = app.control(
                    rid, "approve", info["action_id"], "fixture: verified proposed price fix"
                )
            elif stage == "crash":
                original = Sandbox.write

                def interrupt(self: Sandbox, path: str, content: str) -> None:
                    """先执行真实文件替换，再以退出码 77 立即终止子进程，模拟结果提交前中断。"""
                    original(self, path, content)
                    os._exit(77)

                # 故障只注入当前临时进程，不影响实际业务入口。
                with patch.object(Sandbox, "write", interrupt):
                    app.resume(rid)
                raise AssertionError("worker missed write")
            elif stage == "resolve":
                assert info["state"] == "UNKNOWN_RESULT"
                assert (repo / "src/price.py").read_text() == BEFORE.replace(
                    "> 100", ">= 100"
                ).replace("amount - 1", "amount * 9 // 10")
                run = app.control(
                    rid, "applied", info["action_id"], "fixture: compared file to intended change"
                )
            else:
                run = app.resume(rid)
        (work / (stage + ".json")).write_text(json.dumps(run.summary()))
        if transport is not None:
            spans = exporter.get_finished_spans()
            (transport / (stage + ".pb")).write_bytes(encode_spans(spans).SerializeToString())


def exercise(work: Path, out: Path, transport: Path | None) -> None:
    """依次执行申请、批准、中断、恢复、核对和继续六个阶段。

    核对每个进程的退出码、状态及文件标识，确保恢复后未再次替换目标文件。
    将测试结果、逐阶段快照和日志保存在 out，便于与平台 Trace 交叉核对。
    """
    if transport is not None:
        transport.mkdir(parents=True, exist_ok=True)
    price = work / "repo/src/price.py"
    price.parent.mkdir(parents=True)
    price.write_text(BEFORE)
    (work / "repo/test_price.py").write_text(TEST)
    states = {
        "start": "WAITING_APPROVAL",
        "approve": "READY",
        "crash": None,
        "recover": "UNKNOWN_RESULT",
        "resolve": "READY",
        "continue": "COMPLETED",
    }
    ctx = multiprocessing.get_context("spawn")
    processes = []
    identity = None
    for stage, state in states.items():
        worker = ctx.Process(target=phase, args=(work, stage, transport))
        worker.start()
        worker.join(60)
        if worker.is_alive():
            worker.kill()
            worker.join()
            raise TimeoutError(stage)
        assert worker.exitcode == (77 if stage == "crash" else 0), (stage, worker.exitcode)
        item: dict[str, Any] = {"phase": stage, "exit_code": worker.exitcode}
        if stage == "crash":
            identity = (price.stat().st_ino, price.stat().st_mtime_ns)
        else:
            result = json.loads((work / (stage + ".json")).read_text())
            assert result["state"] == state, (stage, result["state"])
            item["result"] = result
        if identity is not None:
            assert identity == (price.stat().st_ino, price.stat().st_mtime_ns)
        processes.append(item)
    rid = (work / "rid").read_text()
    with Harness(work / "state") as app:
        details = app.inspect(rid)
    history = details.pop("history")
    assert sum(e["event"] == "tool.start" and e.get("tool") == "write_file" for e in history) == 1
    assert [e["exit_code"] for e in details["evidence"] if e["type"] == "test"] == [1, 0, 0]
    assert details["used"]["tools"] == 7
    log = (work / "state/events.jsonl").read_text()
    trace_ids = {
        e["trace_id"]: e["event"]
        for e in map(json.loads, log.splitlines())
        if e["event"] in ("harness.run.end", "operator.approve.end", "operator.applied.end")
        and e.get("trace_id")
    }
    out.mkdir(parents=True, exist_ok=True)
    record = {
        "run_id": rid,
        "mode": "Fake Model, scripted operator, real process exit and pytest",
        "processes": processes,
        "write_count": 1,
        "file_unchanged_after_crash": True,
        "finished_trace_ids": trace_ids,
        "final": details,
    }
    (out / "recovery.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    (out / "audit.jsonl").write_text("".join(json.dumps(e) + "\n" for e in history))
    (out / "events.jsonl").write_text(log)
    print(rid, details["state"], trace_ids)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--otlp-dir", type=Path)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        exercise(Path(tmp), args.out, args.otlp_dir)

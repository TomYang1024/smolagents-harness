"""通过新的 CLI 进程执行临时任务，只读查询 Langfuse，验证追踪是否自动入库。"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import requests
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
MARKER = ROOT / ".venv" / ".guarded-tracing-enabled"
ENDPOINT = "http://127.0.0.1:14317"


class ProbeError(Exception):
    """可直接展示的验收错误，不包含请求头、凭据或上游响应正文。"""


def verify_trace(
    data: dict[str, Any], result: dict[str, Any], tid: str, ids: set[str], live: bool
) -> bool:
    """核对服务端 Trace 与本次 CLI 结果是否属于同一运行且证据完整。

    tid 是本次运行产生的 Trace ID，ids 是本地记录的模型请求 ID 集合。
    所有观测节点都必须有输入输出。live 模式还逐个核对网关调用与 Token 用量。
    平台仍在处理或证据不匹配时返回 False。
    """
    if data.get("id") != tid or data.get("name") != "harness.run":
        return False
    source = data.get("input")
    output = data.get("output")
    if not isinstance(source, dict) or not isinstance(output, dict):
        return False
    if source.get("run_id") != result["run_id"] or output.get("state") != "COMPLETED":
        return False
    if source.get("model_type") != ("gateway" if live else "fake"):
        return False
    observations = data.get("observations") or []
    if missing_io(observations):
        return False
    operations = {o["name"] for o in observations}
    if not {"harness.run", "model.request", "tool.dispatch"}.issubset(operations):
        return False

    def attrs(o: dict) -> dict:
        """读取观测节点的 OTel 属性，兼容没有 metadata 或 attributes 的记录。"""
        return (o.get("metadata") or {}).get("attributes") or {}

    requests_seen = {
        attrs(o).get("request_id") for o in observations if o["name"] == "model.request"
    }
    if not ids or requests_seen != ids:
        return False
    if live:
        generations = [o for o in observations if o["type"] == "GENERATION"]
        by_id = {attrs(o).get("app.llm.request_id"): o for o in generations}
        if set(by_id) != ids or len(generations) != len(ids):
            return False
        if not usage_matches(result, output, observations, by_id):
            return False
    return True


def usage_matches(result: dict, output: dict, observations: list[dict], by_id: dict) -> bool:
    """核对根节点、本地用量和各模型请求对应的网关计数。

    by_id 以请求 ID 为键。缓存与推理是子项，只比较对应字段，不重复相加。
    逐项合计缺少任一分量时，要求汇总字段同样保留未知状态。
    """
    totals = result.get("token_usage")
    if not totals or output.get("token_usage") != totals:
        return False
    per_request = []
    for span in observations:
        if span.get("name") != "model.request":
            continue
        fields = span["metadata"]["attributes"]
        gateway = by_id[fields["request_id"]]
        usage = gateway.get("usage") or {}
        detail = span.get("output")
        if not isinstance(detail, dict) or not isinstance(gateway["output"], dict):
            return False
        for name in ("input", "output", "total"):
            count = detail.get(name + "_tokens")
            if type(count) is not int or count != usage.get(name):
                return False
        for key in (
            "input_tokens",
            "output_tokens",
            "cached_input_tokens",
            "reasoning_tokens",
            "total_tokens",
        ):
            if detail.get(key) != gateway["output"].get(key):
                return False
        per_request.append(detail)
    if len(per_request) != len(by_id):
        return False
    for key in (
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "reasoning_tokens",
        "total_tokens",
    ):
        values = [d.get(key) for d in per_request]
        expected = (
            sum(v for v in values if type(v) is int)
            if all(type(v) is int for v in values)
            else None
        )
        if totals.get(key) != expected:
            return False
    return True


def missing_io(observations: list[dict[str, Any]]) -> list[str]:
    """逐个返回输入或输出缺失的节点名，保留同名节点以免漏报部分失败。"""
    return [
        str(o.get("name", "unnamed"))
        for o in observations
        if any(
            not o.get(key) or o[key] in ("null", "undefined", "{}", "[]")
            for key in ("input", "output")
        )
    ]


def cli_run(tmp: Path, live: bool) -> tuple[dict, str, set[str]]:
    """在 tmp 中创建包含随机整数的样例，运行代码理解并核对模型答案。

    live=True 时通过真实网关调用付费模型，否则使用固定回复。
    返回运行摘要、根 Trace ID 和本次模型请求 ID 集合。缺少有效结果时抛出 ProbeError。
    """
    repo = tmp / "repo"
    repo.mkdir()
    number = secrets.randbelow(9000) + 1000
    (repo / "sample.py").write_text(f"def points():\n    return {number}\n")
    home = tmp / "state"
    cfg = tmp / "probe.toml"
    cfg.write_text("[limits]\nrounds=7\nrequests=7\nseconds=90\ntokens=12000\n")
    cmd = [
        sys.executable,
        "-m",
        "guarded_harness",
        "--home",
        str(home),
        "run",
        "--root",
        str(repo),
        "--config",
        str(cfg),
        "--kind",
        "understand",
        "--task",
        "Use read_file on sample.py. What integer does points return? Use final_answer with answer containing the number and references [{path: sample.py, line: 2}].",
    ]
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.lower().startswith(("otel_", "langfuse_", "harness_"))
    }
    env.update(no_grpc_proxy="127.0.0.1,localhost", OTEL_TRACES_SAMPLER="always_on")
    if live:
        # 移除端点环境变量后，验证真实 CLI 能否从当前虚拟环境自动启用导出。
        token = os.getenv("HARNESS_GATEWAY_TOKEN") or dotenv_values(
            ROOT / ".env.gateway.local", interpolate=False
        ).get("GATEWAY_API_KEYS")
        if not token:
            raise ProbeError("未配置本机网关令牌，请在本机设置 HARNESS_GATEWAY_TOKEN。")
        env.update(
            HARNESS_GATEWAY_TOKEN=token.split(",")[0],
            HARNESS_GATEWAY_URL="http://127.0.0.1:28080",
            HARNESS_MODEL=os.getenv("HARNESS_MODEL", "deepseek-flash"),
        )
        with requests.Session() as http:
            http.trust_env = False
            health = http.get(
                env["HARNESS_GATEWAY_URL"] + "/health/ready", timeout=4, allow_redirects=False
            )
            if health.status_code != 200 or health.json().get("status") != "ready":
                raise ProbeError("本机 Gateway 未就绪。")
    else:
        env.update(
            OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=ENDPOINT, OTEL_EXPORTER_OTLP_TRACES_PROTOCOL="grpc"
        )
        messages = tmp / "script.json"
        calls = [
            ("read_file", {"path": "sample.py"}),
            (
                "final_answer",
                {"answer": str(number), "references": [{"path": "sample.py", "line": 2}]},
            ),
        ]
        messages.write_text(
            json.dumps(
                [
                    {
                        "tool_calls": [
                            {"id": name, "function": {"name": name, "arguments": json.dumps(args)}}
                        ]
                    }
                    for name, args in calls
                ]
            )
        )
        cmd += ["--fake", str(messages)]
    rsp = subprocess.run(cmd, env=env, cwd=ROOT, text=True, capture_output=True, timeout=120)
    if not rsp.stdout.strip():
        raise ProbeError(f"CLI 未输出运行状态，退出码 {rsp.returncode}。请检查项目依赖。")
    run = json.loads(rsp.stdout)
    if run["state"] != "COMPLETED" or str(number) not in run["answer"]:
        raise ProbeError(f"新任务没有完成，状态为 {run['state']}，原因为 {run['reason']}。")
    events = [json.loads(line) for line in (home / "events.jsonl").read_text().splitlines()]
    tid = next((e.get("trace_id") for e in events if e["event"] == "run.result"), None)
    if not tid:
        raise ProbeError("本地未创建 Trace，请检查 observability-sdk[otel] 与 CLI 启用状态。")
    return run, tid, {e["request_id"] for e in events if e["event"] == "model.result"}


def verify(live: bool) -> None:
    """验证本机项目认证，发起新任务并轮询对应的 Langfuse Trace。

    通过后保存验收摘要。无费用探针还会为当前项目虚拟环境写入启用标记。
    超过轮询期限、关键节点缺失或用量不匹配时抛出 ProbeError。
    """
    base = "http://127.0.0.1:" + str(int(os.getenv("LANGFUSE_PORT", "13000")))
    auth = os.getenv("LANGFUSE_OTLP_AUTH")
    if not auth or not auth.startswith("Basic "):
        raise ProbeError("缺少项目认证，先运行 ./scripts/tracing.sh configure。")
    with requests.Session() as http:
        http.trust_env = False
        with http.get(base + "/api/public/health", timeout=4, allow_redirects=False) as resp:
            if resp.status_code != 200 or resp.json().get("status") != "OK":
                raise ProbeError("Langfuse 健康检查失败。")
        http.headers["Authorization"] = auth
        if (
            http.get(base + "/api/public/projects", timeout=5, allow_redirects=False).status_code
            != 200
        ):
            raise ProbeError("Langfuse 项目认证失败，请重新配置本机密钥。")
        with tempfile.TemporaryDirectory(prefix="trace-check-") as tmp:
            run, tid, ids = cli_run(Path(tmp), live)
            print("Checking auto-export:", tid, flush=True)
            deadline = time.monotonic() + 60
            gaps: list[str] = []
            while time.monotonic() < deadline:
                resp = http.get(
                    base + "/api/public/traces/" + tid, allow_redirects=False, timeout=5
                )
                if resp.status_code == 200:
                    data = resp.json()
                    gaps = missing_io(data.get("observations") or [])
                if resp.status_code == 200 and verify_trace(data, run, tid, ids, live):
                    evidence = dict(
                        run_id=run["run_id"],
                        trace_id=tid,
                        model_type=run["model_type"],
                        request_ids=sorted(ids),
                        tokens=run["used"]["tokens"],
                        token_usage=run["token_usage"],
                        state=run["state"],
                        observations=len(data["observations"]),
                        observations_with_io=len(data["observations"]) - len(gaps),
                        collector=ENDPOINT,
                        url=base + data["htmlPath"],
                        verified_at=int(time.time()),
                    )
                    out = ROOT / "evidence" / "live"
                    out.mkdir(exist_ok=True, parents=True)
                    (out / ("auto-real.json" if live else "auto-probe.json")).write_text(
                        json.dumps(evidence, indent=2) + "\n"
                    )
                    if not live:
                        MARKER.touch(mode=0o600)
                    if live:
                        u = run["token_usage"]
                        hit = u["cache_hit_pct"]
                        print(
                            "Input cache hit rate:", f"{hit:.2f}%" if hit is not None else "unknown"
                        )
                        print(
                            f"Tokens: {u['input_tokens']} input + {u['output_tokens']} output = {u['total_tokens']} total (cached: {u['cached_input_tokens']}, reasoning: {u['reasoning_tokens']})"
                        )
                    print("Verified:", evidence["url"], flush=True)
                    return
                if resp.status_code not in (200, 404, 429, 502, 503, 504):
                    raise ProbeError(f"Langfuse HTTP {resp.status_code}")
                time.sleep(2)
            if gaps:
                raise ProbeError(f"有 {len(gaps)} 个节点缺少输入或输出，请检查网关摘要转换配置。")
            raise ProbeError(
                "60 秒内未查到完整且用量一致的 Trace，请检查 Collector、凭据和 Token 统计。"
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--live", action="store_true", help="Also invoke the paid model on a temporary file."
    )
    args = parser.parse_args()
    try:
        verify(False)
        if args.live:
            verify(True)
    except ProbeError as exc:
        raise SystemExit(str(exc)) from None
    except (
        requests.RequestException,
        ValueError,
        KeyError,
        subprocess.TimeoutExpired,
        OSError,
    ) as exc:
        raise SystemExit("追踪验证失败，请检查本地服务与环境。" + type(exc).__name__) from None

"""从本机 Langfuse 的单条 Trace 读取模型用量，兼容新旧缓存和推理字段。"""

from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

import requests

from guarded_harness.usage import cache_metrics


def count(value: object) -> int | None:
    """接受非负整数或最多 19 位的纯数字字符串，布尔值和非法输入返回 None。"""
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 19:
        return int(value)
    return value if type(value) is int and value >= 0 else None


def token_report(trace: dict[str, Any]) -> dict[str, Any]:
    """按 GENERATION 节点统计单条 Trace 的逐次用量与输入缓存比例。

    优先读取输出摘要，再读取 OTel 属性和历史用量字段。HTTP、适配器和父节点
    不重复计入。输入和输出之和与原生 langfuse_total 分开保存，便于核对历史差异。
    """
    rows = []
    for span in trace.get("observations") or []:
        if span.get("type") != "GENERATION":
            continue
        usage = span.get("usage") or {}
        details = span.get("usageDetails") or {}
        attrs = (span.get("metadata") or {}).get("attributes") or {}
        out = span.get("output") if isinstance(span.get("output"), dict) else {}
        inputs = count(
            out.get("input_tokens", attrs.get("gen_ai.usage.input_tokens", usage.get("input")))
        )
        outputs = count(
            out.get("output_tokens", attrs.get("gen_ai.usage.output_tokens", usage.get("output")))
        )
        total = inputs + outputs if inputs is not None and outputs is not None else None
        cached = count(
            out.get(
                "cached_input_tokens",
                attrs.get(
                    "gen_ai.usage.cache_read.input_tokens", details.get("input_cached_tokens")
                ),
            )
        )
        reasoning = count(
            out.get(
                "reasoning_tokens",
                attrs.get(
                    "app.llm.reasoning_tokens",
                    attrs.get(
                        "gen_ai.usage.reasoning.output_tokens",
                        details.get("reasoning.output_tokens"),
                    ),
                ),
            )
        )
        rows.append(
            dict(
                **cache_metrics(inputs, cached),
                request_id=attrs.get("app.llm.request_id"),
                model=span.get("model"),
                input_tokens=inputs,
                output_tokens=outputs,
                total_tokens=total,
                cached_input_tokens=cached,
                reasoning_tokens=reasoning,
                langfuse_total=count(usage.get("total")),
            )
        )
    report: dict[str, Any] = {"trace_id": trace.get("id"), "generations": len(rows)}
    for key in (
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cached_input_tokens",
        "reasoning_tokens",
        "langfuse_total",
    ):
        counts = [r[key] for r in rows if r[key] is not None]
        report[key] = sum(counts) if counts and len(counts) == len(rows) else None
    report.update(cache_metrics(report["input_tokens"], report["cached_input_tokens"]))
    report["calls"] = rows
    return report


def main(tid: str) -> None:
    """校验 Trace ID 和本机认证，只读查询 Langfuse 并输出 JSON，用安全摘要报告请求失败。"""
    if not re.fullmatch(r"[a-f0-9]{32}", tid):
        raise SystemExit("请输入 32 位 Trace ID")
    base = f"http://127.0.0.1:{int(os.environ.get('LANGFUSE_PORT', '13000'))}"
    auth = os.environ.get("LANGFUSE_OTLP_AUTH", "")
    if not auth.startswith("Basic "):
        raise SystemExit("请先配置本机 Langfuse 项目认证")
    with requests.Session() as http:
        http.trust_env = False
        res = http.get(base + "/api/public/health", timeout=4, allow_redirects=False)
        if res.status_code != 200 or res.json().get("status") != "OK":
            raise SystemExit("Langfuse 未就绪")
        res = http.get(
            base + "/api/public/traces/" + tid,
            headers={"Authorization": auth},
            timeout=10,
            allow_redirects=False,
        )
        if res.status_code != 200:
            raise SystemExit(f"Langfuse HTTP {res.status_code}")
        print(json.dumps(token_report(res.json()), indent=2))


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (ValueError, requests.RequestException, IndexError) as exc:
        raise SystemExit("查询失败，请检查 Trace ID 和本地服务。") from exc

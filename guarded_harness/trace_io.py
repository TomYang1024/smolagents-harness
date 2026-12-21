"""为 Langfuse 构造精简的输入输出摘要，避免导出完整运行快照和对话正文。"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from observability_sdk import RedactionPolicy
from opentelemetry import trace

from .state_store import Run

_POLICY = RedactionPolicy()
_LOG = logging.getLogger(__name__)


def _publish(side: str, data: dict[str, Any], root: bool) -> None:
    """将选定字段脱敏并写入当前 Span。根操作同时设置 Trace 字段，导出失败只告警。"""
    try:
        span = trace.get_current_span()
        if not span.is_recording():
            return
        value = json.dumps(_POLICY.sanitize(data), ensure_ascii=False)
        span.set_attribute("langfuse.observation." + side, value)
        if root:
            span.set_attribute("langfuse.trace." + side, value)
    except Exception as exc:
        _LOG.warning("Trace summary unavailable (%s)", type(exc).__name__)


def run_result(run: Run) -> dict[str, Any]:
    """提取终态、预算和证据数量。暂停时给出待处理动作，完成时给出引用数量。"""
    result = {
        "token_usage": run.token_usage(),
        "state": run.state,
        "step": run.step,
        "reason": run.reason,
        "used": dict(run.used),
        "unknown_usage": len(run.unknown),
        "evidence_count": len(run.evidence),
    }
    if run.pending:
        result["action_id"] = run.pending.get("action_id")
        result["approval"] = run.pending.get("status")
    if run.state == "WAITING_APPROVAL":
        result["next"] = "Review Diff and approve or reject"
    if run.state == "COMPLETED":
        result["reference_count"] = len(run.references)
        result["verified"] = True
    return result


@contextmanager
def summary(run: Run, *, root: bool = False, **details: Any) -> Iterator[dict[str, Any]]:
    """记录当前操作的输入，在退出时发布调用方补充的输出摘要。

    上下文返回可写字典。root=True 时附带运行级结果。只传入适合展示的元数据，
    发生异常时保留错误类别并继续向上抛出。
    """
    _publish("input", {"run_id": run.run_id, "kind": run.kind, "step": run.step, **details}, root)
    result: dict[str, Any] = {}
    try:
        yield result
    except BaseException as exc:
        result["error_type"] = type(exc).__name__
        raise
    finally:
        output = run_result(run) if root else {"state": run.state}
        _publish("output", {**output, **result}, root)

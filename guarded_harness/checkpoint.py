"""从最近提交的运行状态判断能否继续，处理工作区变化和不确定的写入结果。"""

from __future__ import annotations

import hashlib
import json

from .state_store import TERMINAL, Conflict, Run


def version(files: dict[str, str]) -> str:
    """对按路径排序的文件摘要计算版本标识，避免遍历顺序变化导致证据失效。"""
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def restore(run: Run, files: dict[str, str]) -> None:
    """根据当前文件摘要原地更新 run 的恢复状态，不执行工具或提交事务。

    已登记执行意图但缺少结果的写入优先进入 UNKNOWN_RESULT。
    工作区变化会使相关批准失效。已结束的运行不能恢复，会抛出 Conflict。
    """
    if run.state in TERMINAL:
        raise Conflict("run already stopped")
    p = run.pending
    if p.get("status") == "executing":
        p["status"] = "unknown"
    if files != run.files:
        run.drift = True
        if p.get("status") in {"approved", "pending"}:
            p["status"] = "expired"
    if p.get("status") == "unknown":
        run.state = run.reason = "UNKNOWN_RESULT"
    elif run.drift:
        run.state = "REVIEW"
        run.reason = "WORKSPACE_CHANGED"
    elif run.test_issue:
        run.state = "REVIEW"
        run.reason = "TEST_CONFLICT"
    elif p.get("status") == "pending":
        run.state = run.reason = "WAITING_APPROVAL"
    else:
        run.state = "READY"
        run.reason = ""


def review(run: Run, action_id: str, decision: str, files: dict[str, str]) -> None:
    """校验并应用一次人工决定，实际持久化由持锁的调用方完成。

    decision 可为 approved、rejected、applied 或 not-applied。确认未生效且
    工作区未变化时，生成新的待批动作并保留旧记录。确认已生效时仅在文件与预期
    一致时解除版本冲突。标识错误、决定冲突或审批过期时抛出 Conflict。
    """
    restore(run, files)
    p = run.pending
    if not p or p["action_id"] != action_id:
        raise Conflict("no such pending action")
    if decision in ("approved", "rejected"):
        if p["status"] != "pending" or run.drift:
            raise Conflict("approval not pending or stale")
        p["status"] = decision
    elif decision in ("applied", "not-applied"):
        if p["status"] != "unknown":
            raise Conflict("action does not need resolution")
        p["status"] = decision
        if decision == "applied" and p["expected"] == files:
            run.files = files
            run.drift = False
        elif decision == "not-applied" and not run.drift:
            # 保留旧动作供追溯，新动作必须另行授权。
            run.actions.append({**p, "status": "not-applied"})
            p["replaces"] = action_id
            p["action_id"] = run.next_action()
            p["status"] = "pending"
    else:
        raise Conflict("invalid decision")
    restore(run, files)

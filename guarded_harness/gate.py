"""校验工具请求并返回放行、拒绝或待批决定。执行副作用由 Harness 负责。"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from .sandbox import Sandbox, SandboxError

SCHEMAS: dict[str, tuple[str, ...]] = {
    "list_files": (),
    "read_file": ("path",),
    "write_file": ("path", "content"),
    "run_test": ("name",),
    "final_answer": ("answer",),
}


@dataclass
class Call:
    """一次工具请求。id 来自模型，action_id 是持久化审批使用的内部标识。"""

    id: str
    name: str
    arguments: Any
    action_id: str = ""


@dataclass
class Decision:
    """门禁结果。rule 说明命中规则，fingerprint 用于连续调用计数，error 供模型纠错。"""

    decision: str
    rule: str
    error: dict[str, str] = field(default_factory=dict)
    fingerprint: str = ""
    sandbox: str = ""


class Gate:
    """在工具执行前集中校验参数、任务权限、重复动作和审批状态。"""

    def __init__(self, sandbox: Sandbox | None = None, *, repair: bool = False, limit: int = 2):
        """repair 决定是否允许申请写入，limit 限制连续相同请求。缺少沙箱时拒绝受限操作。"""
        self.sandbox = sandbox
        self.repair = repair
        self.limit = limit

    def check(
        self, call: Call, *, previous: str = "", count: int = 0, approval: str = ""
    ) -> Decision:
        """解析参数并返回 Decision，不执行工具。

        成功解析 JSON 后会把 call.arguments 替换为字典。previous 和 count
        描述之前的连续调用，approval 来自持久化状态。写入既需要符合路径策略，
        也需要有效审批。调用方还须核对动作 ID、工作区版本和预算。
        参数错误返回带原调用 ID 的拒绝结果，便于关联模型请求。
        """

        def deny(code: str, reason: str) -> Decision:
            """用固定错误码和安全说明构造拒绝响应，保留模型的原始调用 ID。"""
            return Decision("deny", code, {"code": code, "reason": reason, "tool_call_id": call.id})

        if call.name not in SCHEMAS:
            return deny("UNKNOWN_TOOL", "unregistered tool")
        if isinstance(call.arguments, str):
            try:
                call.arguments = json.loads(call.arguments)
            except (ValueError, RecursionError):
                return deny("INVALID_ARGUMENTS", "arguments must be valid JSON")
        args = call.arguments
        fields = SCHEMAS[call.name]
        if not isinstance(args, dict):
            return deny("INVALID_ARGUMENTS", "arguments must be an object")
        for key in fields:
            if not isinstance(args.get(key), str) or (key != "content" and not args[key].strip()):
                return deny("INVALID_ARGUMENTS", f"{key} must be a string")
        optional = {"references", "test_issue"} if call.name == "final_answer" else set()
        if "test_issue" in args and (not self.repair or not isinstance(args["test_issue"], str)):
            return deny("INVALID_ARGUMENTS", "test_issue requires a repair task and text")
        if set(args) - set(fields) - optional or not isinstance(args.get("references", []), list):
            return deny("INVALID_ARGUMENTS", "unexpected fields or invalid references")
        fingerprint = hashlib.sha256(
            json.dumps([call.name, args], sort_keys=True).encode()
        ).hexdigest()
        if previous == fingerprint and count >= self.limit:
            return Decision(
                "deny",
                "REPEATED",
                {"code": "REPEATED", "reason": "consecutive limit", "tool_call_id": call.id},
                fingerprint,
            )
        write = call.name == "write_file"
        if write and not self.repair:
            return deny("READ_ONLY", "only repair permits writing")
        bounded = call.name in ("read_file", "run_test", "write_file")
        if bounded:
            if self.sandbox is None:
                return deny("NO_SANDBOX", "sandbox required")
            try:
                if call.name == "run_test":
                    self.sandbox.validate_command(args["name"])
                else:
                    self.sandbox.validate_path(args["path"], write=write)
            except SandboxError as exc:
                blocked = deny(exc.code, str(exc))
                blocked.sandbox = "blocked"
                return blocked
        if write:
            if approval in ("", "pending"):
                return Decision(
                    "wait", "APPROVAL_REQUIRED", fingerprint=fingerprint, sandbox="passed"
                )
            if approval != "approved":
                return deny("INVALID_APPROVAL", "approval unavailable")
        return Decision(
            "allow",
            "approved" if write else "valid",
            fingerprint=fingerprint,
            sandbox="passed" if bounded else "",
        )

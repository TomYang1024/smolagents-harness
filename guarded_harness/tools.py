"""执行已获准的工具操作，收集文件变更及测试结果供最终验收。"""

from __future__ import annotations

import difflib
import hashlib
import tempfile
import xml.etree.ElementTree as ET
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .checkpoint import version
from .sandbox import Sandbox, SandboxError
from .state_store import Run


def box_for(r: Run, commands: dict[str, list[str]] | None = None) -> Sandbox:
    """根据运行配置创建沙箱。可为单次测试传入附加报告路径的受控命令表。"""
    return Sandbox(
        Path(r.root),
        commands if commands is not None else r.config["commands"],
        writable=tuple(r.config["writable"]),
    )


def proposal(r: Run, box: Sandbox, path: str, content: str) -> dict[str, Any]:
    """准备写入审批所需的 Diff、原工作区版本和预期文件摘要，不改动目标文件。

    新文件使用空内容作为比较基线。编码错误或内容超限时抛出 SandboxError，
    避免用户批准一个实际无法提交的提案。
    """
    try:
        data = content.encode()
    except UnicodeError as exc:
        raise SandboxError("INVALID_TEXT", "expected UTF-8 text") from exc
    if len(data) > box.max_file_bytes:
        raise SandboxError("TOO_LARGE", "proposed file exceeds byte limit")
    try:
        before = box.read(path)
    except SandboxError as exc:
        if exc.code != "NOT_FOUND":
            raise
        before = ""
    diff = "".join(
        difflib.unified_diff(
            before.splitlines(True),
            content.splitlines(True),
            fromfile="a/" + path,
            tofile="b/" + path,
        )
    )
    expected = dict(r.files)
    expected[path] = hashlib.sha256(data).hexdigest()
    return {"diff": diff, "expected": expected, "version": version(r.files), "status": "pending"}


def write_evidence(r: Run) -> None:
    """将待批动作的实际变更与目标版本写入运行证据。仅在写入完成或确认已生效后调用。"""
    p = r.pending
    r.evidence.append(
        dict(
            type="write",
            action_id=p["action_id"],
            path=p["arguments"]["path"],
            diff=p["diff"],
            version=version(p["expected"]),
        )
    )


def execute_test(
    r: Run, box: Sandbox, name: str, timeout: float, cancelled: Callable[[], bool]
) -> dict[str, Any]:
    """执行白名单中的测试命令，将结果加入运行证据，并向模型返回受限摘要。

    为 pytest 附加临时 JUnit 报告，记录实际通过、失败和跳过的用例。
    超时、取消或执行期间工作区变化都会使证据失效。没有报告不能证明修复成功。
    完整的用例列表保存在运行状态中，每类最多向模型返回前 20 项。
    """
    argv = box.validate_command(name)
    with tempfile.TemporaryDirectory(prefix="harness-report-") as temp:
        report = Path(temp) / "result.xml"
        is_pytest = Path(argv[0]).name in ("pytest", "py.test") or argv[1:3] == ["-m", "pytest"]
        if is_pytest:
            box = box_for(r, {name: [*argv, f"--junitxml={report}"]})
        out = box.run(name, timeout=timeout, cancelled=cancelled)
        passed, failed, skipped = [], [], []
        if report.is_file() and not report.is_symlink() and report.stat().st_size < 8_000_000:
            try:
                cases = ET.parse(report).iter("testcase")
                for case in cases:
                    identifier = case.get("classname", "") + "::" + case.get("name", "")
                    if case.find("skipped") is not None:
                        skipped.append(identifier)
                    elif case.find("failure") is not None:
                        failed.append(identifier)
                    elif case.find("error") is None:
                        passed.append(identifier)
            except ET.ParseError:
                pass
        valid = not out["timed_out"] and not out["cancelled"] and box.snapshot() == r.files
        r.evidence.append(
            dict(
                type="test",
                version=version(r.files),
                command=argv,
                name=name,
                regression_source=r.regression_source,
                valid=valid,
                passed=passed,
                failed=failed,
                skipped=skipped,
                **out,
            )
        )
        return dict(out, passed=passed[:20], failed=failed[:20], skipped=skipped[:20])

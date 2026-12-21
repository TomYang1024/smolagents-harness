"""根据工具采集的证据和当前工作区版本判定完成申请是否成立。"""

from __future__ import annotations

import re
from typing import Any

from .checkpoint import version
from .state_store import Run


def missing(run: Run, references: list[Any]) -> list[str]:
    """返回需要补充的证据列表。空列表表示当前证据检查通过。

    代码理解会核对引用是否指向本次读取的文件及有效行号或符号，语义仍需人工判断。
    测试修复需有写入前的失败基线、当前版本的变更和最后一次写入之后的通过记录。
    即使文件内容后来改回原样，也不能复用中间版本的测试。此函数不会执行测试。
    """
    current = version(run.files)
    if run.drift or run.pending:
        return ["operator review required"]
    if run.kind == "understand":
        reads = {
            e["path"]: e["text"]
            for e in run.evidence
            if e["type"] == "read" and e["version"] == current
        }
        if not references:
            return ["cite a read path and a line or symbol"]
        issues = []
        for i, ref in enumerate(references):
            if not isinstance(ref, dict) or not isinstance(ref.get("path"), str):
                issues.append(f"invalid reference {i}")
                continue
            src = reads.get(ref["path"], "")
            line = ref.get("line")
            symbol = ref.get("symbol")
            if not (
                type(line) is int
                and 1 <= line <= len(src.splitlines())
                or isinstance(symbol, str)
                and symbol.isidentifier()
                and re.search(r"\b" + re.escape(symbol) + r"\b", src)
            ):
                issues.append(f"reference {i} needs current read and valid line or symbol")
        return issues
    target = run.config["target"]
    issues = []
    first_write = next(
        (i for i, e in enumerate(run.evidence) if e["type"] == "write"), len(run.evidence)
    )
    failures = [
        e
        for e in run.evidence[:first_write]
        if e["type"] == "test"
        and e["name"] == target
        and e["failed"]
        and e["exit_code"] == 1
        and e["valid"]
    ]
    if not failures:
        issues.append("reproduce the target failure before writing")
    changes = [e for e in run.evidence if e["type"] == "write" and e["diff"]]
    if (
        not changes
        or changes[-1]["version"] != current
        or (failures and failures[-1]["version"] == current)
    ):
        issues.append("approved source diff for current version")
    last_write = max((i for i, e in enumerate(run.evidence) if e["type"] == "write"), default=-1)
    for name in dict.fromkeys([target, *run.config["regression"]]):
        last = next(
            (
                e
                for e in reversed(run.evidence[last_write + 1 :])
                if e["type"] == "test" and e["name"] == name and e["version"] == current
            ),
            None,
        )
        if (
            not last
            or not last["valid"]
            or last["exit_code"] != 0
            or not last["passed"]
            or last["skipped"]
        ):
            issues.append(f"run and pass {name} on current version")
        elif name == target and failures and not set(failures[-1]["failed"]) <= set(last["passed"]):
            issues.append("rerun all original failed tests")
    return issues

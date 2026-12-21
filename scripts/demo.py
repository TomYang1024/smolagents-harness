"""在临时仓库中用脚本化回复驱动多个 CLI 进程，实际执行文件替换和 pytest。"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
BEFORE = """def price(amount):
    if amount > 100:
        return amount - 1
    return amount
"""
TEST = """from src.price import price


def test_boundary():
    assert price(100) == 90


def test_full_discount():
    assert price(200) == 180
    assert price(50) == 50
"""


def script() -> list[dict[str, Any]]:
    """构造先修复边界、再修复折扣计算的两轮工具请求，用于验证回归失败后的继续执行。"""
    steps = []

    def call(tool: str, **args: Any) -> None:
        """将参数编码为模型协议要求的 JSON 字符串，并为本步分配独立调用 ID。"""
        steps.append(
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": f"tool-{len(steps) + 1}",
                        "type": "function",
                        "function": {"name": tool, "arguments": json.dumps(args)},
                    }
                ],
            }
        )

    call("read_file", path="src/price.py")
    call("read_file", path="test_price.py")
    call("run_test", name="boundary")
    first = BEFORE.replace("> 100", ">= 100").replace("amount - 1", "amount - 10")
    call("write_file", path="src/price.py", content=first)
    call("run_test", name="boundary")
    call("run_test", name="suite")
    call(
        "write_file", path="src/price.py", content=first.replace("amount - 10", "amount * 9 // 10")
    )
    call("run_test", name="boundary")
    call("run_test", name="suite")
    call("final_answer", answer="已修复满 100 打九折的边界与折扣计算。原用例和回归套件均已通过。")
    return steps


def demo(work: Path, out: Path) -> None:
    """在 work 下创建一次性样例，将结果、恢复过程、审计和日志写到 out。

    自动审批仅用于脚本生成的固定样例。子命令执行失败或写入次数不符时终止验证，
    不把部分运行输出作为成功证据。
    """
    repo = work / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "price.py").write_text(BEFORE)
    (repo / "test_price.py").write_text(TEST)
    messages = work / "fake.json"
    messages.write_text(json.dumps(script()))
    home = work / "state"
    history = []

    def cli(*args: str) -> Any:
        """启动隔离的 CLI 进程并解析 JSON 返回值。记录可复现的命令，替换本机临时路径。"""
        proc = subprocess.run(
            [sys.executable, "-m", "guarded_harness", "--home", str(home), *args],
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
            env={k: v for k, v in os.environ.items() if not k.startswith(("HARNESS_", "OTEL_"))},
        )
        data = json.loads(proc.stdout)
        if args[0] not in {"inspect", "audit"}:
            history.append(
                {
                    "command": ("harness " + " ".join(args))
                    .replace(str(work), "<tmp>")
                    .replace(str(ROOT), "."),
                    "result": data,
                }
            )
        return data

    current = cli(
        "run",
        "--root",
        str(repo),
        "--kind",
        "repair",
        "--config",
        str(ROOT / "examples" / "repair.toml"),
        "--fake",
        str(messages),
        "--task",
        "修复 price 满 100 打九折的计算，跑原用例和回归测试。",
    )
    rid = current["run_id"]
    for _ in range(2):
        assert current["state"] == "WAITING_APPROVAL", current
        cli("approve", rid, current["action_id"], "--reason", "reviewed fixture diff")
        current = cli("resume", rid)
    assert current["state"] == "COMPLETED", current
    details = cli("inspect", rid)
    audit = cli("audit", rid)
    writes = [e for e in audit if e["event"] == "tool.result" and e.get("tool") == "write_file"]
    assert len(writes) == len(set(e["action_id"] for e in writes)) == 2
    out.mkdir(parents=True, exist_ok=True)

    def save(name: str, value: Any) -> None:
        """将单项样例证据以带缩进的 UTF-8 JSON 写入指定输出文件。"""
        (out / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n")

    save(
        "run.json",
        {
            "mode": "Fake Model",
            "task": "满 100 打九折",
            "result": current,
            "evidence": details["evidence"],
            "source": (repo / "src" / "price.py").read_text(),
        },
    )
    save(
        "recovery.json",
        {"mode": "Fake Model", "run_id": rid, "processes": history, "writes": writes},
    )
    (out / "audit.jsonl").write_text(
        "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in audit)
    )
    (out / "events.jsonl").write_bytes((home / "events.jsonl").read_bytes())
    print(f"{rid}: {current['state']}, {current['step']} calls, {len(writes)} distinct writes")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as root:
        demo(Path(root), args.out)

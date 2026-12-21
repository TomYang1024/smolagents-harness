"""解析命令行操作，按运行 ID 查询或修改状态，统一返回 JSON 结果。"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .sandbox import SandboxError
from .state_store import Conflict

if TYPE_CHECKING:
    from .harness import Harness
    from .state_store import Run


def configure_local_tracing(marker: Path) -> None:
    """当前虚拟环境的 Collector 已验证时，为本进程启用本地 gRPC 导出。

    显式指定端点、禁用 SDK 或关闭追踪导出时保留原配置。
    该函数仅设置环境变量，不发起测试请求或修改用户的 Shell 配置。
    """
    if not marker.is_file() or any(
        os.getenv(k) for k in ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "OTEL_EXPORTER_OTLP_ENDPOINT")
    ):
        return
    if (
        os.getenv("OTEL_SDK_DISABLED", "").lower() in ("true", "1", "yes")
        or os.getenv("OTEL_TRACES_EXPORTER", "").lower() == "none"
    ):
        return
    os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = "http://127.0.0.1:14317"
    os.environ["OTEL_EXPORTER_OTLP_TRACES_PROTOCOL"] = "grpc"
    os.environ.setdefault("OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", "3")
    exclusions = os.getenv("no_grpc_proxy") or os.getenv("no_proxy") or os.getenv("NO_PROXY", "")
    os.environ["no_grpc_proxy"] = ",".join(filter(None, (exclusions, "127.0.0.1", "localhost")))


def _parser() -> argparse.ArgumentParser:
    """构建子命令及其参数约束。人工决定必须带理由，写入核对的两种结论互斥。"""
    parser = argparse.ArgumentParser(prog="harness", description="Guarded repository tasks")
    parser.add_argument(
        "--home",
        type=Path,
        default=os.getenv("HARNESS_HOME", "~/.local/state/guarded-harness"),
        help="Private state directory outside the workspace (default: HARNESS_HOME)",
    )
    commands = parser.add_subparsers(dest="verb", required=True)
    run = commands.add_parser("run", help="Create a new task")
    run.add_argument("--root", type=Path, default=Path("."), help="Target workspace")
    run.add_argument("--task", required=True)
    run.add_argument("--kind", required=True, choices=("understand", "repair"))
    run.add_argument("--config", type=Path, help="Explicit trusted TOML outside the workspace")
    run.add_argument("--model", help="Gateway model ID (default: config or HARNESS_MODEL)")
    run.add_argument("--target", help="Test alias for the original failure (default: target)")
    run.add_argument("--regression", action="append", help="Regression test alias; repeatable")
    run.add_argument("--fake", type=Path, help="Offline JSON array of assistant messages")
    for name, help_text in (
        ("status", "Show run state and remaining budgets"),
        ("usage", "Show token totals and individual model request counts"),
        ("approvals", "Review the waiting action"),
        ("inspect", "Inspect a pending action or workspace change"),
        ("approve", "Approve one action without executing it"),
        ("reject", "Reject one action"),
        ("resume", "Continue after checking the saved state"),
        ("cancel", "Request cancellation"),
        ("resolve", "Record an operator decision about an uncertain write"),
        ("replan", "Replan using the current workspace"),
        ("audit", "Read the audit trail"),
    ):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("run_id")
        if name in {"approve", "reject", "resolve"}:
            sub.add_argument("action_id")
        if name == "resolve":
            mode = sub.add_mutually_exclusive_group(required=True)
            mode.add_argument("--applied", action="store_const", dest="resolution", const="applied")
            mode.add_argument(
                "--not-applied", action="store_const", dest="resolution", const="not-applied"
            )
        if name in {"resolve", "cancel", "replan", "approve", "reject"}:
            sub.add_argument("--reason", required=True)
        if name == "audit":
            sub.add_argument("--action-id")
            sub.add_argument("--tool-call-id")
    return parser


def _start(app: Harness, args: argparse.Namespace) -> Run:
    """读取仓库外的可信 TOML 配置并启动任务，返回首次暂停或结束时的运行状态。

    命令行选项优先。真实运行需要模型 ID，离线模式要求回复文件为对象数组。
    创建运行后立即把 run_id 写入标准错误流，便于任务执行期间从另一终端取消。
    """
    root = args.root
    config: dict[str, Any] = {}
    if args.config:
        path = args.config.expanduser().resolve(strict=True)
        if path.is_relative_to(root):
            raise Conflict("trusted config must be outside the workspace")
        with path.open("rb") as file:
            config = tomllib.load(file)
        if config.keys() - {"model", "target", "regression", "commands", "writable", "limits"}:
            raise Conflict("unsupported config key")
    for name in ("model", "target"):
        if getattr(args, name) is not None:
            config[name] = getattr(args, name)
    config.setdefault("target", "target")
    fake = None
    if args.fake:
        fake = json.loads(args.fake.expanduser().read_text(encoding="utf-8"))
        if not isinstance(fake, list) or not all(isinstance(item, dict) for item in fake):
            raise Conflict("--fake requires an array of assistant messages")
    else:
        config.setdefault("model", os.getenv("HARNESS_MODEL", ""))
        if not isinstance(config["model"], str) or not config["model"].strip():
            raise Conflict("set --model, config model or HARNESS_MODEL")
    return app.start(
        root,
        args.task,
        args.kind,
        config,
        fake,
        regression=args.regression,
        on_created=lambda rid: print(json.dumps({"run_id": rid}), file=sys.stderr, flush=True),
    )


def _execute(app: Harness, args: argparse.Namespace) -> tuple[dict | list, int]:
    """将已解析的命令交给 Harness，返回可序列化的结果和退出码。

    查询命令只读取快照或审计。需要人工决定时校验非空理由。
    退出码 0 也可能表示等待审批，是否完成应读取 state。
    """
    if args.verb == "run":
        run = _start(app, args)
    elif args.verb == "status":
        run = app.store.load(args.run_id)
    elif args.verb == "usage":
        run = app.store.load(args.run_id)
        return {
            "run_id": run.run_id,
            "token_usage": run.token_usage(),
            "known_total": run.used["tokens"],
            "by_request": run.usage_by_request,
            "unknown_request_ids": run.unknown,
        }, 0
    elif args.verb == "resume":
        run = app.resume(args.run_id)
    elif args.verb in ("inspect", "approvals"):
        return app.inspect(args.run_id), 0
    elif args.verb == "audit":
        events = app.store.audit(args.run_id)
        if args.action_id is not None:
            events = [row for row in events if row.get("action_id") == args.action_id]
        if args.tool_call_id is not None:
            events = [row for row in events if row.get("toolCallId") == args.tool_call_id]
        return events, 0
    else:
        verb = args.resolution if args.verb == "resolve" else args.verb
        if not args.reason.strip():
            raise Conflict("reason must not be blank")
        run = app.control(args.run_id, verb, getattr(args, "action_id", ""), args.reason.strip())
    return run.summary(), 1 if run.state in {"FAILED", "STOPPED"} else 0


def main() -> int:
    """执行命令并返回进程退出码。

    正常结果写入标准输出，错误摘要写入标准错误流。FAILED 和 STOPPED 返回 1，
    参数或运行环境错误返回 2。原始异常可能携带凭据，因此只报告安全的错误类别。
    """
    args = _parser().parse_args()
    from .harness import Harness

    try:
        home = args.home.expanduser().resolve()
        if args.verb == "run":
            args.root = args.root.expanduser().resolve(strict=True)
            if home.is_relative_to(args.root):
                raise Conflict("state directory must be outside the target repository")
        marker = Path(sys.prefix) / ".guarded-tracing-enabled"
        if marker.is_file() and args.verb not in (
            "status",
            "usage",
            "approvals",
            "inspect",
            "audit",
        ):
            from .state_store import StateStore

            live = (
                args.fake is None
                if args.verb == "run"
                else StateStore(home).load(args.run_id).fake is None
            )
            if live:
                configure_local_tracing(marker)
        with Harness(home) as app:
            data, code = _execute(app, args)
    except (Conflict, SandboxError) as exc:
        error = {"error": getattr(exc, "code", "CONFLICT"), "message": str(exc)}
    except (OSError, sqlite3.Error):
        error = {"error": "STORAGE_ERROR"}
    except (ValueError, TypeError, KeyError, RecursionError):
        error = {"error": "INVALID_INPUT"}
    except Exception:
        error = {"error": "INTERNAL_ERROR"}
    else:
        print(json.dumps(data, ensure_ascii=False))
        return code
    print(json.dumps(error), file=sys.stderr)
    return 2

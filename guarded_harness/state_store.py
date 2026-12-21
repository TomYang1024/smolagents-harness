"""按运行保存 SQLite 检查点与审计，使用进程锁协调恢复和人工操作。"""

from __future__ import annotations

import fcntl
import json
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from . import audit
from .usage import cache_metrics

DEFAULTS = {
    "rounds": 30,
    "requests": 40,
    "tools": 100,
    "tokens": 100000,
    "seconds": 1800,
    "timeout": 120,
    "repeat": 2,
}
TERMINAL = {"COMPLETED", "CANCELLED", "STOPPED", "FAILED"}
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cached_input_tokens", "reasoning_tokens")


class Conflict(ValueError):
    """请求不适用于当前运行状态、标识或配置时抛出的业务异常。"""


@dataclass
class Run:
    """可跨进程恢复的业务快照。

    history 和 evidence 可能含源码，仅保存在可信本地目录。pending 记录待核对的单个动作，
    queue 保留模型回复中尚未完成的调用，used 在恢复和重新规划后继续累计。
    """

    root: str
    task: str
    kind: str
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    config: dict[str, Any] = field(default_factory=dict)
    state: str = "READY"
    reason: str = ""
    plan: list[str] = field(default_factory=list)
    step: int = 0
    used: dict[str, Any] = field(
        default_factory=lambda: dict(rounds=0, requests=0, tools=0, tokens=0, seconds=0.0)
    )
    unknown: list[str] = field(default_factory=list)
    usage_by_request: dict[str, dict[str, int | None]] = field(default_factory=dict)
    request_id: str = ""
    previous: str = ""
    count: int = 0
    history: list[dict[str, Any]] = field(default_factory=list)
    queue: list[dict[str, Any]] = field(default_factory=list)
    counted_action: str = ""
    pending: dict[str, Any] = field(default_factory=dict)
    actions: list[dict[str, Any]] = field(default_factory=list)
    files: dict[str, str] = field(default_factory=dict)
    evidence: list[dict[str, Any]] = field(default_factory=list)
    answer: str = ""
    references: list[dict[str, Any]] = field(default_factory=list)
    fake: list[dict[str, Any]] | None = None
    drift: bool = False
    test_issue: str = ""
    regression_source: str | None = None

    @property
    def limits(self) -> dict[str, int]:
        """合并默认上限和当前运行的配置，返回独立字典。"""
        return DEFAULTS | self.config.get("limits", {})

    def next_action(self) -> str:
        """为一次动作生成新标识，避免把模型重复给出的调用 ID 当成同一份授权。"""
        return uuid.uuid4().hex

    def record_usage(self, total: int | None, metadata: dict[str, Any]) -> None:
        """按当前请求 ID 回填网关用量，同一请求的总量只扣减一次。

        total 为 None 时保留未知标记。metadata 中的缓存和推理数量属于输入、
        输出的子项，不能再次加到总预算。即使响应截断也可记录已返回的用量。
        """
        if self.request_id not in self.unknown:
            return
        self.usage_by_request[self.request_id] = {
            **{key: metadata.get(key) for key in TOKEN_FIELDS},
            "total_tokens": total,
        }
        if total is not None:
            self.unknown.remove(self.request_id)
            self.used["tokens"] += total

    def token_usage(self) -> dict[str, int | float | None]:
        """按请求汇总 Token 明细与缓存命中率。

        只有全部请求都提供某个分项时，才返回其合计。存在未知用量时总数为 None，
        已知部分仍在 used 中。命中率按总输入加权计算。
        """
        count = self.used["requests"]
        result: dict[str, int | None] = {}
        for key in TOKEN_FIELDS:
            known = [
                item[key] for item in self.usage_by_request.values() if item.get(key) is not None
            ]
            result[key] = (
                sum(v for v in known if v is not None) if count and len(known) == count else None
            )
        return {
            **result,
            **cache_metrics(result["input_tokens"], result["cached_input_tokens"]),
            "total_tokens": self.used["tokens"] if not self.unknown else None,
            "requests": count,
            "unknown_requests": len(self.unknown),
        }

    def summary(self) -> dict[str, Any]:
        """生成 CLI 可用的状态、证据引用和预算摘要。用量不完整时不显示精确的 Token 余额。"""
        remaining = {k: max(0, self.limits[k] - v) for k, v in self.used.items()}
        if self.unknown:
            remaining["tokens"] = None
        return dict(
            run_id=self.run_id,
            kind=self.kind,
            state=self.state,
            reason=self.reason,
            step=self.step,
            action_id=self.pending.get("action_id"),
            approval=self.pending.get("status"),
            workspace_changed=self.drift,
            used=self.used,
            limits=self.limits,
            remaining=remaining,
            unknown_usage=len(self.unknown),
            token_usage=self.token_usage(),
            consecutive=self.count,
            answer=self.answer,
            references=self.references,
            model_type="gateway" if self.fake is None else "fake",
            plan=self.plan,
            regression=self.config["regression"] if self.kind == "repair" else [],
            regression_source=self.regression_source,
        )


class StateStore:
    """将运行、审计和取消标志保存在同一私有目录，目录应位于目标仓库之外。"""

    def __init__(self, home: Path):
        """准备存储目录、SQLite 文件、业务表和禁止修改审计记录的触发器。"""
        self.home = home.resolve()
        self.home.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.db = self.home / "runs.sqlite3"
        if not self.db.exists():
            self.db.touch(mode=0o600, exist_ok=True)
        with closing(self.connect()) as db:
            db.executescript(
                """
            CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY, state TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cancelled(id TEXT PRIMARY KEY);
            """
                + audit.DDL
            )

    def connect(self) -> sqlite3.Connection:
        """打开一个新连接，锁等待上限为五秒。调用方负责事务和连接关闭。"""
        return sqlite3.connect(self.db, timeout=5)

    @contextmanager
    def exclusive(self, rid: str) -> Iterator[None]:
        """在上下文内独占指定运行的操作锁。

        锁已被其他进程持有时立即抛出 Conflict。退出上下文或进程终止时释放锁，
        独立的取消请求仍可在持锁期间写入。
        """
        self.check_id(rid)
        with (self.home / f"{rid}.lock").open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise Conflict("run is busy") from exc
            yield

    @staticmethod
    def check_id(rid: str) -> None:
        """要求运行 ID 为 32 位小写十六进制，防止任意字符串进入锁文件路径。"""
        if len(rid) != 32 or any(c not in "0123456789abcdef" for c in rid):
            raise Conflict("invalid run id")

    def save(self, run: Run, event: str, **fields: Any) -> None:
        """用单个事务更新最新运行快照并追加审计。

        event 和 fields 描述这次状态改变。若审计插入失败，快照更新也会回滚。
        文件写入等外部副作用不属于该事务，必须通过执行意图处理异常恢复。
        """
        payload = json.dumps(asdict(run), separators=(",", ":"))
        with closing(self.connect()) as db, db:
            db.execute(
                "INSERT INTO runs VALUES(?,?) ON CONFLICT(id) DO UPDATE SET state=excluded.state",
                (run.run_id, payload),
            )
            audit.append(
                db,
                run.run_id,
                event,
                dict(step=run.step, state=run.state, request_id=run.request_id, **fields),
            )

    def load(self, rid: str) -> Run:
        """按运行 ID 还原最近提交的 Run。格式不合法或没有对应运行时抛出 Conflict。"""
        self.check_id(rid)
        with closing(self.connect()) as db:
            row = db.execute("SELECT state FROM runs WHERE id=?", (rid,)).fetchone()
        if not row:
            raise Conflict("unknown run id")
        return Run(**json.loads(row[0]))

    def audit(self, rid: str) -> list[dict[str, Any]]:
        """校验运行 ID 并返回该运行按序排列的只追加审计记录。"""
        self.check_id(rid)
        with closing(self.connect()) as db:
            return audit.events(db, rid)

    def cancel(self, rid: str, actor: str, reason: str) -> None:
        """独立持久化取消请求和操作者原因。执行进程轮询后才会停止当前操作。"""
        if self.load(rid).state in TERMINAL:
            raise Conflict("already stopped")
        with closing(self.connect()) as db, db:
            db.execute("INSERT OR IGNORE INTO cancelled VALUES (?)", (rid,))
            audit.append(db, rid, "cancel.request", {"actor": actor, "reason": reason})

    def cancelled(self, rid: str) -> bool:
        """查询指定运行是否已收到取消请求，不等待执行进程释放运行锁。"""
        with closing(self.connect()) as db:
            return db.execute("SELECT 1 FROM cancelled WHERE id=?", (rid,)).fetchone() is not None

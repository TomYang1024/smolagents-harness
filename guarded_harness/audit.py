"""在运行状态事务中追加审计记录，按数据库分配的顺序还原决策。"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import Any

DDL = """
CREATE TABLE IF NOT EXISTS audit (
 seq INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT NOT NULL, entry TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_run ON audit(run,seq);
CREATE TRIGGER IF NOT EXISTS immutable_update BEFORE UPDATE ON audit
BEGIN SELECT RAISE(ABORT,'audit is append-only'); END;
CREATE TRIGGER IF NOT EXISTS immutable_delete BEFORE DELETE ON audit
BEGIN SELECT RAISE(ABORT,'audit is append-only'); END;
"""


def append(db: sqlite3.Connection, run_id: str, event: str, fields: dict[str, Any]) -> None:
    """在调用方的 SQLite 事务中追加一条带 UTC 时间和主体的审计事件。

    fields 应为已脱敏元数据。此处不单独提交，确保事件与对应检查点同时生效或回滚。
    """
    record = {
        "timestamp": datetime.now(UTC).isoformat(),
        "run_id": run_id,
        "event": event,
        "actor": "harness",
        **fields,
    }
    db.execute("INSERT INTO audit(run,entry) VALUES (?,?)", (run_id, json.dumps(record)))


def events(db: sqlite3.Connection, run_id: str) -> list[dict[str, Any]]:
    """按递增序号读取指定运行的审计事件，保留原字段并补充 seq。无记录时返回空列表。"""
    return [
        dict(json.loads(data), seq=seq)
        for seq, data in db.execute(
            "SELECT seq,entry FROM audit WHERE run=? ORDER BY seq", (run_id,)
        )
    ]

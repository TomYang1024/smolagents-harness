"""提供逐行追加的本地 JSONL 输出和可检查的内存输出。"""

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Protocol


class EventSink(Protocol):
    """接收已脱敏事件的输出协议。直接写入失败时必须向调用方报告。"""

    def write(self, event: Mapping[str, object]) -> None:
        """写入一条已脱敏事件，失败时抛出异常。"""
        ...

    def flush(self) -> None:
        """刷新当前目标尚未提交的缓冲内容。"""
        ...

    def close(self) -> None:
        """释放由输出目标持有的资源，调用者负责安排关闭时机。"""
        ...


class InMemorySink:
    """按写入顺序保存事件，供测试检查上下文和脱敏效果。"""

    def __init__(self) -> None:
        """创建独立的事件列表，避免不同测试共享记录。"""
        self.events: list[dict[str, object]] = []

    def write(self, event: Mapping[str, object]) -> None:
        """保留已脱敏事件的浅拷贝，便于断言字段内容。"""
        self.events.append(dict(event))

    def flush(self) -> None:
        """事件已同步加入列表，无待刷新的缓冲区。"""

    def close(self) -> None:
        """关闭时保留已有事件，供测试在上下文退出后检查。"""


class JsonlSink:
    """向可信路径追加诊断事件。文件在单次写入后关闭，日志不能代替持久化审计。"""

    def __init__(self, path: str | Path) -> None:
        """只保存路径，首次写入时再创建目录和文件。"""
        self.path = Path(path)

    def write(self, event: Mapping[str, object]) -> None:
        """以 UTF-8 追加一行 JSON。写入不完整时抛出 OSError，退出前关闭描述符。"""
        data = (json.dumps(dict(event), ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            if os.write(fd, data) != len(data):
                raise OSError("partial JSONL write")
        finally:
            os.close(fd)

    def flush(self) -> None:
        """每次写入后已关闭文件，无用户态缓冲需要刷新。"""

    def close(self) -> None:
        """此输出不长期持有文件描述符，可安全重复关闭。"""

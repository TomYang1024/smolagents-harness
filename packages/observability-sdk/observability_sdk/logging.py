"""通过可选的 logging 扩展将标准库与 structlog 事件写到同一个 JSON 输出流。"""

from __future__ import annotations

import copy
import logging
import logging.handlers
import queue
import sys
import threading
from collections.abc import MutableMapping
from dataclasses import dataclass
from typing import IO, Any

import structlog
from opentelemetry import trace


def current_trace_ids() -> tuple[str | None, str | None]:
    """返回当前 Span 的 (trace_id, span_id)。没有有效 Span 时返回 (None, None)。"""
    ctx = trace.get_current_span().get_span_context()
    if not ctx.is_valid:
        return None, None
    return format(ctx.trace_id, "032x"), format(ctx.span_id, "016x")


def add_trace_context(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    """为 structlog 事件添加当前 Span 的 ``trace_id`` / ``span_id``。

    已显式设置 trace_id 的事件（如 llm.* 事件使用 SDK 请求 Span 的 ID）不会被覆盖。
    """
    if "trace_id" not in event_dict:
        trace_id, span_id = current_trace_ids()
        if trace_id:
            event_dict["trace_id"] = trace_id
            event_dict["span_id"] = span_id
    return event_dict


class BoundedQueueHandler(logging.handlers.QueueHandler):
    """非阻塞日志队列。队列满时丢弃记录并计数。"""

    def __init__(self, maxsize: int) -> None:
        """创建容量为 maxsize 的日志队列，并将队满丢弃计数置零。"""
        super().__init__(queue.Queue(maxsize=maxsize))
        self.dropped = 0
        self._lock = threading.Lock()

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        # structlog 的记录携带预处理好的 dict，原样保留给 ProcessorFormatter；
        # 标准库（如 uvicorn）的记录在调用线程中先格式化消息，避免参数对象在后台线程中被修改
        """保留结构化字典，普通日志则在入队前复制并格式化，避免参数被后续修改。"""
        if isinstance(record.msg, dict):
            return record
        record = copy.copy(record)
        record.msg = record.getMessage()
        record.args = None
        return record

    def enqueue(self, record: logging.LogRecord) -> None:
        """尝试立即入队。队满时只增加 dropped 计数，调用线程无需等待。"""
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            with self._lock:
                self.dropped += 1


@dataclass
class LoggingHandle:
    """持有队列和监听线程，供进程退出时排空日志并解除根日志处理器。"""

    handler: BoundedQueueHandler
    listener: logging.handlers.QueueListener

    @property
    def dropped(self) -> int:
        """返回本处理器因队列已满而丢弃的记录数。"""
        return self.handler.dropped

    def shutdown(self) -> None:
        """排空队列并停止写入线程（幂等）。进程退出前必须调用，否则可能丢失末尾日志。"""
        if self.listener._thread is not None:
            self.listener.stop()
        root = logging.getLogger()
        if self.handler in root.handlers:
            root.removeHandler(self.handler)


def configure_logging(
    *,
    level: str = "INFO",
    service: str | None = None,
    queue_size: int = 10_000,
    stream: IO[str] | None = None,
) -> LoggingHandle:
    """为进程配置 JSON 日志，返回负责停止监听线程的句柄。

    level 设置根日志级别，service 补充缺失的服务名，stream 默认使用标准输出。
    queue_size 限制待写记录数量。退出时调用句柄的 shutdown() 以处理剩余日志。
    """
    # structlog 记录与标准库记录共用的处理器链（保证两类日志字段一致）
    shared: list[Any] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        add_trace_context,
    ]
    if service:

        def add_service(_l: Any, _m: str, ed: MutableMapping[str, Any]) -> Any:
            """只补充缺失的服务名，保留调用方已指定的 service。"""
            ed.setdefault("service", service)
            return ed

        shared.append(add_service)

    structlog.configure(
        processors=[
            structlog.stdlib.filter_by_level,
            *shared,
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[*shared, structlog.processors.format_exc_info],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.JSONRenderer(ensure_ascii=False, default=str),
        ],
    )
    # 链路：日志调用 → 有界队列（调用线程，非阻塞）→ 后台线程 → JSON → stdout
    out = logging.StreamHandler(stream or sys.stdout)
    out.setFormatter(formatter)
    queue_handler = BoundedQueueHandler(queue_size)
    listener = logging.handlers.QueueListener(queue_handler.queue, out, respect_handler_level=False)
    root = logging.getLogger()
    # 重复调用时移除旧的队列 Handler，避免日志重复输出
    for h in list(root.handlers):
        if isinstance(h, BoundedQueueHandler):
            root.removeHandler(h)
    root.addHandler(queue_handler)
    root.setLevel(level.upper())
    listener.start()
    return LoggingHandle(handler=queue_handler, listener=listener)

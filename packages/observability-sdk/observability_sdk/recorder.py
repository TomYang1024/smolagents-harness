"""将当前操作的日志、Span 和耗时指标关联到同一组上下文标识。"""

from __future__ import annotations

from asyncio import CancelledError
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from time import monotonic
from typing import TYPE_CHECKING

from opentelemetry import trace

from .context import EventContext
from .telemetry import attributes

if TYPE_CHECKING:
    from .runtime import Observability


class Recorder:
    """绑定上下文的事件记录器。子操作继承标识，输出由共享运行时管理。"""

    def __init__(self, runtime: Observability, context: EventContext) -> None:
        """绑定现有运行时与只读上下文。记录器不拥有输出资源。"""
        self._runtime = runtime
        self._context = context

    def bind(self, **fields: str | int | float | bool | None) -> Recorder:
        """派生新的记录器，允许为当前请求或动作覆盖标识，不影响其他调用。"""
        return Recorder(self._runtime, self._context.bind(**fields))

    def event(self, name: str, /, **fields: object) -> None:
        """记录带 UTC 时间的事件。同名字段以绑定上下文为准，正文应由调用方排除。"""
        self._runtime._write(
            {
                **fields,
                **self._context.fields,
                "event": name,
                "timestamp": datetime.now(UTC).isoformat(),
            }
        )

    def trace_headers(self) -> dict[str, str]:
        """返回当前 Span 的 W3C 传播头。没有有效追踪上下文时返回空字典。"""
        return self._runtime.telemetry.headers()

    @contextmanager
    def operation(self, name: str, /, **fields: object) -> Iterator[Recorder]:
        """在上下文内记录操作开始、结束、耗时和异常类型。

        name 应使用稳定的操作名，避免把运行 ID 当作指标标签。fields 只描述本次操作。
        上下文返回当前记录器。异常和取消会继续向上传播，追踪中不写入原始异常正文。
        正常退出仅表示调用未抛异常，业务结果仍需通过事件或输出摘要记录。
        """
        tel = self._runtime.telemetry
        details = self._runtime._policy.sanitize({**fields, **self._context.fields})
        # No business exception or raw traceback is passed to the tracer.
        cleanup = ExitStack()
        span: trace.Span = trace.INVALID_SPAN
        with self._runtime._diagnostic():
            span = cleanup.enter_context(
                tel.tracer.start_as_current_span(
                    name,
                    attributes=attributes(details),
                    record_exception=False,
                    set_status_on_exception=False,
                )
            )
        try:
            start = monotonic()
            self.event(name + ".start", **fields)
            outcome = "success"
            failure = {}
            try:
                yield self
            except BaseException as exc:
                outcome = "cancelled" if isinstance(exc, CancelledError) else "error"
                failure = {"error_type": type(exc).__name__}
                with self._runtime._diagnostic():
                    span.set_status(trace.StatusCode.ERROR)
                raise
            finally:
                elapsed = monotonic() - start
                self.event(name + ".end", duration_s=elapsed, outcome=outcome, **failure)
                with self._runtime._diagnostic():
                    span.set_attribute("operation.outcome", outcome)
                    tel.record(name, outcome, elapsed)
        finally:
            with self._runtime._diagnostic():
                cleanup.close()

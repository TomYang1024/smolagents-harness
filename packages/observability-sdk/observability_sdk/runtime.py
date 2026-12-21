"""管理脱敏、事件分发和资源释放，隔离诊断故障与业务执行。"""

import logging
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from types import TracebackType
from typing import Self

from opentelemetry import trace

from .context import EventContext
from .recorder import Recorder
from .redaction import RedactionPolicy
from .sinks import EventSink
from .telemetry import Telemetry, attributes

_log = logging.getLogger(__name__)


class Observability:
    """为一次记录会话共享脱敏策略、输出目标和遥测对象。"""

    def __init__(
        self,
        *,
        sinks: Iterable[EventSink] = (),
        policy: RedactionPolicy | None = None,
        telemetry: Telemetry | None = None,
    ) -> None:
        """保存传入的输出目标。未指定策略或遥测对象时使用默认实现。"""
        self._sinks = tuple(sinks)
        self._policy = policy or RedactionPolicy()
        self._closed = False
        self.telemetry = telemetry or Telemetry()
        self.failures = 0

    def bind(self, **fields: str | int | float | bool | None) -> Recorder:
        """创建绑定运行或请求标识的记录器，字段值必须是标量。"""
        return Recorder(self, EventContext(fields))

    @contextmanager
    def _diagnostic(self) -> Iterator[None]:
        """隔离单个诊断操作的异常，累计失败次数并仅告警异常类型。"""
        try:
            yield
        except Exception as exc:
            self.failures += 1
            _log.warning("diagnostic output unavailable (%s)", type(exc).__name__)

    def _write(self, fields: dict[str, object]) -> None:
        """将脱敏后的事件关联到当前 Span，再逐一分发给输出目标。

        某个目标写入异常时仍尝试其余目标。关闭后调用会抛出 RuntimeError。
        本方法不确认审计持久化，禁止用诊断写入成功作为工具放行依据。
        """
        if self._closed:
            raise RuntimeError("recording session closed")
        clean = self._policy.sanitize(fields)
        span = trace.get_current_span()
        ctx = span.get_span_context()
        if ctx.is_valid:
            clean.update(trace_id=format(ctx.trace_id, "032x"), span_id=format(ctx.span_id, "016x"))
            with self._diagnostic():
                if span.is_recording():
                    span.add_event(str(clean["event"]), attributes(clean))
        for sink in self._sinks:
            with self._diagnostic():
                sink.write(clean)

    def flush(self) -> None:
        """分别刷新各输出和遥测缓冲区，单个目标失败不影响其余目标。"""
        for sink in self._sinks:
            with self._diagnostic():
                sink.flush()
        with self._diagnostic():
            self.telemetry.flush()

    def close(self) -> None:
        """幂等地刷新借用的输出并关闭遥测。调用者仍负责关闭自己传入的输出目标。"""
        if not self._closed:
            self._closed = True
            for sink in self._sinks:
                with self._diagnostic():
                    sink.flush()
            with self._diagnostic():
                self.telemetry.close()

    def __enter__(self) -> Self:
        """把当前会话交给上下文使用，允许创建多个共享输出的记录器。"""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """退出时调用 close()，保留业务代码抛出的异常。"""
        self.close()

"""封装可选的 OpenTelemetry 追踪、指标和跨服务上下文传递。"""

import logging
import os
from collections.abc import Mapping
from typing import Self

from opentelemetry import metrics, trace
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from .setup import TelemetryHandle, configure_telemetry

_log = logging.getLogger(__name__)


def attributes(fields: Mapping[str, object]) -> dict[str, str | int | float | bool]:
    """筛选标量属性供 Span 使用，忽略空值和嵌套容器。调用前须先脱敏。"""
    return {k: v for k, v in fields.items() if isinstance(v, (str, int, float, bool))}


class Telemetry:
    """管理操作计数和耗时。只负责关闭通过 from_env 创建的资源。"""

    def __init__(
        self, *, tracer: trace.Tracer | None = None, meter: metrics.Meter | None = None
    ) -> None:
        """使用注入或全局的追踪与指标接口，创建操作计数器及以秒为单位的直方图。"""
        self._handle: TelemetryHandle | None = None
        self.tracer = tracer or trace.get_tracer("observability_sdk")
        self._propagator = TraceContextTextMapPropagator()
        selected = meter or metrics.get_meter("observability_sdk")
        self._count = selected.create_counter("operation.count")
        self._latency = selected.create_histogram("operation.duration", unit="s")

    @classmethod
    def from_env(cls, service_name: str) -> Self:
        """显式配置 OTLP 地址后才创建专用导出器，保留原有全局 Provider。

        没有地址时沿用全局接口。缺少扩展或初始化失败时仅告警异常类型，
        本地事件仍可写入。指标导出需要单独配置指标端点。
        """
        if not (
            os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT")
            or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
        ):
            return cls()
        try:
            handle = configure_telemetry(
                service_name,
                metrics_enabled=bool(os.getenv("OTEL_EXPORTER_OTLP_METRICS_ENDPOINT")),
                set_global=False,
            )
        except Exception as exc:
            _log.warning("OTLP unavailable (%s)", type(exc).__name__)
            return cls()
        instance = cls(tracer=handle.tracer, meter=handle.meter)
        instance._handle = handle
        return instance

    def headers(self) -> dict[str, str]:
        """只传播当前 Span 的 W3C 上下文，不附带业务字段或服务凭据。"""
        headers: dict[str, str] = {}
        self._propagator.inject(headers)
        return headers

    def record(self, operation: str, outcome: str, seconds: float) -> None:
        """按操作名和结果累计调用次数与耗时，elapsed_s 单位为秒。"""
        labels = {"operation": operation, "outcome": outcome}
        self._count.add(1, labels)
        self._latency.record(seconds, labels)

    def flush(self) -> None:
        """只刷新本实例创建的导出器，不干预借用的全局 Provider。"""
        if self._handle:
            self._handle.force_flush()

    def close(self) -> None:
        """关闭由 from_env 创建的遥测句柄，重复调用不会再次关闭。"""
        if self._handle:
            self._handle.shutdown()

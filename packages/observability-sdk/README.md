# observability-sdk

Python 3.11+ 的诊断日志、追踪和指标。核心包依赖 OpenTelemetry API。默认导入不会配置根日志器、创建文件或启动导出线程。

## 本地记录

```python
from observability_sdk import JsonlSink, Observability

with Observability(sinks=[JsonlSink("runtime.jsonl")]) as runtime:
    run = runtime.bind(run_id="run-1")
    with run.bind(step_id=1, request_id="req-1").operation("agent.request") as request:
        headers = request.trace_headers()
        request.event("gate.decision", decision="denied", rule="approval_required")
```

`bind()` 复制标量上下文。派生对象相互隔离，适合传递给异步任务。跨线程时显式传递记录器和正在使用的 OpenTelemetry 上下文。`operation()` 记录起止、秒数、异常类别和取消，并将原异常传给调用方。这里的 success 仅表示作用域正常返回，业务是否完成由调用方独立判定。

每次写入以 UTF-8 追加一行 JSON。文件应放在受信任且独立于被操作仓库的目录。跨进程恢复使用相同的业务标识。诊断输出失败时记录独立告警并累计 `runtime.failures`。对必须落盘的审计，应由宿主另行执行事务提交并检查成功状态。

`Observability.close()` 可重复调用，刷新借用的输出，关闭 `Telemetry.from_env` 创建的私有导出器。注入的 sink、tracer 和 meter 仍归调用方管理。请在所有并发任务结束后关闭。

## 可选功能

- `observability-sdk[otel]` 安装 OTel SDK 和 gRPC OTLP 导出器。设置 `OTEL_EXPORTER_OTLP_ENDPOINT` 或 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`，在构造函数中传入 `telemetry=Telemetry.from_env("guarded-harness")`。设置 `OTEL_EXPORTER_OTLP_METRICS_ENDPOINT` 可同时导出指标。HTTP/protobuf 需另装匹配的 `opentelemetry-exporter-otlp-proto-http`。通过 Collector 路由至 Langfuse，客户端不持有 Langfuse 凭据。
- `request.trace_headers()` 仅注入 W3C traceparent 和 tracestate。网关会话和请求 ID 由宿主设置。追踪未启用时仍可用业务 ID 查询本地事件。
- `observability-sdk[logging]` 提供兼容原网关的 `observability_sdk.logging.configure_logging()`。该显式入口会配置全局 structlog 和标准库日志，进程退出前应对返回的句柄调用 `shutdown()`。仅使用本地 JSONL 时无需调用。
- `observability_sdk.setup.configure_telemetry()` 是供网关使用的进程级初始化函数。导出器按环境变量初始化，每个进程调用一次。

只向记录器传递允许公开的元数据，事件名与字段名使用固定值。内置策略遮蔽常见密钥、身份信息、消息正文和原始工具参数，不能识别任意文本中的所有隐私信息。可额外传入 `policy=RedactionPolicy(extra_keys={"customer_data"})`。日志与指标均不承担审批和工作区恢复职责。

## 验证

在包目录、已安装 dev 依赖的环境中执行。打包测试会借助 uv 创建一次性虚拟环境，首次执行需要依赖源或本地缓存。

```sh
ruff format --check .
ruff check .
mypy --strict observability_sdk
TEST_WHEEL=1 python -m pytest -q
uv build --wheel
```

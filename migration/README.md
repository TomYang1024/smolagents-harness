# provider-model 迁移

当前仓库的 `packages/observability-sdk/` 可单独构建。以下两个补丁针对本机同级的 `provider-model` 工作树生成。应用前请核对目标仓库的版本和已有改动。

| 补丁 | 作用 |
| --- | --- |
| `provider-model.patch` | 包含完整的 observability-sdk 0.1.0、uv 工作区与锁文件、Docker 构建调整、Gateway 与 Provider SDK 的日志和遥测迁移、agent-tools 共享 PII/截断逻辑及迁移测试。保留模型、工具各自的业务处理和旧的公开导入。修复兼容接口重复返回 X-Request-ID 的问题，统一由中间件写入。 |
| `port.patch` | 将 Compose 默认宿主机端口改为 28080，容器及健康检查仍使用 8080。同步更新网关 README 的 Docker 示例。可独立于 SDK 迁移应用。 |

## 应用 O3 迁移

从 Harness 根目录执行以下脚本。默认目标是 `../provider-model`。脚本只应用 SDK 迁移补丁，端口补丁独立保留。

```sh
./scripts/migrate-provider.sh apply
```

| 模式 | 作用 |
| --- | --- |
| `check` | 只读检查补丁是否已应用或可以应用。看到“预检通过”只说明补丁可用。 |
| `apply` | 在目标工作树检查冲突并应用补丁。已应用时跳过写入，继续比较 SDK 源码、校验锁文件并运行兼容测试。 |
| `verify` | 要求目标源码已经完成迁移，运行相同的检查和测试，不再应用补丁。 |

遇到本地冲突时脚本停止，不强制覆盖，也不会提交、重建镜像或重启服务。测试使用目标项目的 `.venv`、当前工作树源码和 uv。若补丁已写入但测试失败，修复报错后使用 `verify` 复验。测试通过后，部署时按目标项目的锁文件同步依赖或重新构建镜像。通过 `PROVIDER_MODEL_DIR` 可在预先准备好的隔离副本演练。只有在原工作树复验通过，才满足当前 O3 的关闭要求。

不应用端口补丁时也可在网关的 Compose 环境设置 `GATEWAY_PUBLISHED_PORT=28080`。已有的环境变量优先于配置默认值。确认端口归属及网关凭据后再按网关部署说明启动或重建。容器访问使用内部的 8080，本机访问使用 `http://127.0.0.1:28080/v1`。若 28080 已被其他进程占用，请勿向未知服务发送令牌或模型内容。

## 验证

核对过两份补丁与原工作树的 `git apply --check`，并在隔离副本重新应用。针对原有模块和迁移结果均使用 Python 3.12。以下命令在迁移后的 provider-model 目录使用已准备的开发环境执行。

```sh
uv lock --check
export PYTHONPATH="$PWD:$PWD/packages/agent-tools:$PWD/packages/observability-sdk"
export LITELLM_LOCAL_MODEL_COST_MAP=True
python -m pytest -q tests/unit/test_observability.py tests/unit/test_usage_hook.py tests/unit/test_config_and_isolation.py tests/integration/test_gateway.py tests/integration/test_observability_link.py
(cd packages/agent-tools && python -m pytest -q tests/test_observability.py tests/test_log_modes.py tests/test_audit.py)
(cd packages/agent-tools && python -m pytest -q tests/test_packaging.py -k 'core_install_has_no_optional_dependencies or artifacts_contain_only_the_package' -m packaging)
(cd packages/observability-sdk && TEST_WHEEL=1 python -m pytest -q)
```

新增 Gateway 测试通过 ASGI 访问真实路由，使用模拟上游服务验证 W3C 父子 Span 和请求 ID。此组兼容测试不重建 Docker 镜像。平台验证步骤见 [操作手册](../README.md)。

## 从 Harness 工作区启用本机端口

以下脚本使用现有 `provider-gateway` Compose 项目及其卷。无需在相邻仓库应用补丁。要求 Docker Compose 支持 `!override`，项目默认位于 `../provider-model`，可通过 `PROVIDER_MODEL_DIR` 指定其他位置。

```sh
./scripts/gateway.sh check
./scripts/gateway.sh up
```

`up` 只更新 Gateway，发布 `127.0.0.1:28080 → 8080`。旧容器需要按新配置重建，直接重启无法改变宿主机映射。如果原项目未配置网关令牌，脚本会使用当前环境的 `HARNESS_GATEWAY_TOKEN` 或生成本地随机令牌，保存在权限受限且被忽略的 `.env.gateway.local`。该文件只用于网关鉴权，厂商凭据仍由原项目管理。不要发送或提交令牌。以后重建容器时继续使用此脚本以保留覆盖配置。

原项目的 3000 端口被占用时，可用以下命令单独启动追踪服务。默认 Langfuse Web 为 `127.0.0.1:13000`，Collector 的 OTLP gRPC 和 HTTP 端口为 `14317` 和 `14318`，仅在宿主机回环地址发布。沿用原项目的 Langfuse 配置、项目认证和数据卷。

```sh
./scripts/tracing.sh check
./scripts/tracing.sh up
./scripts/tracing.sh verify --live  # 可选，另行调用真实模型
```

实测前需在终端设置 Harness 客户端变量。仅当本地令牌由脚本生成时，使用以下方式读取。原项目有独立的网关认证时，应由操作者通过本地受信配置提供对应的客户端令牌。

```sh
export HARNESS_GATEWAY_URL=http://127.0.0.1:28080
export HARNESS_GATEWAY_TOKEN="$(sed -n 's/^GATEWAY_API_KEYS=//p' .env.gateway.local)"
```

迁移后核对网关就绪响应、模型请求 ID 和真实的 Langfuse Trace。Collector 需要使用正确的 `LANGFUSE_OTLP_AUTH`，否则即使两个服务健康，也无法证明 Trace 已入库。

## 首次配置本地 Langfuse 项目

在本机 Langfuse 网页创建项目及项目 API 密钥，然后执行 `./scripts/tracing.sh configure`。按提示输入 Public Key 和 Secret Key。脚本用隐藏输入读取密钥，将认证材料以 Basic 格式写入项目根目录的 `.env.langfuse.local`，权限为 0600，并应用追踪配置。该文件仅编码，未加密，请勿发送或提交。后续 `up` 优先读取此文件。若已通过 `provider-model/.env` 设置 `LANGFUSE_OTLP_AUTH` 且本地认证文件不存在，直接使用 `./scripts/tracing.sh up`。

Collector 保留 telemetry 内网，并通过独立的 otlp-host 网络把接收端口发布到宿主机回环地址。启动检查等待 Web 返回 OK，从 Worker 验证内部网络，再用独立 CLI 进程产生新 Trace。只有在项目中查询到匹配的记录才会创建本机启用标记。参见 [CLI 操作手册](../docs/cli.md)。

### 网关子节点输入输出

`migration/otel-io.yaml` 作为 Collector 的第二份配置叠加到既有的 Langfuse 配置，保留 Jaeger 和 Langfuse 两个导出器。它只为 `provider-gateway` 的缺失字段生成结构化摘要。模型节点展示请求标识、模型、结束原因和用量，HTTP 节点展示方法、路由、状态和耗时，适配器节点展示厂商和执行结果。原始提示词、响应正文、完整 URL、HTTP 头和推理内容均不用于摘要。

第一次应用这份配置需要执行 `./scripts/tracing.sh up --live`，单独运行 verify 只检查现有部署。每个观测节点都要有输入输出。历史数据不会因加载 Collector 配置而自动变化。

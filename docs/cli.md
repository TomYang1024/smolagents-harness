# Guarded Harness 命令行

命令为 `harness`，也可以使用 `python -m guarded_harness`。支持 macOS 和 Linux，要求 Python 3.11 及以上。执行 `harness --help` 或 `harness run --help` 查看参数。

## 离线试跑

下面的示例用两个固定的模型回复读取文件、提交带行号的答案。它只操作临时目录，不需要网关或密钥。

```sh
work=$(mktemp -d)
mkdir "$work/repo"
printf '%s\n' 'def price(): return 42' > "$work/repo/shop.py"
cat > "$work/messages.json" <<'JSON'
[
  {"role":"assistant","tool_calls":[{"id":"c1","type":"function","function":{"name":"read_file","arguments":"{\"path\":\"shop.py\"}"}}]},
  {"role":"assistant","tool_calls":[{"id":"c2","type":"function","function":{"name":"final_answer","arguments":"{\"answer\":\"shop.py 第 1 行的 price 返回 42。\",\"references\":[{\"path\":\"shop.py\",\"line\":1}]}"}}]}
]
JSON
harness --home "$work/state" run --root "$work/repo" --kind understand \
  --task "price 返回多少？" --fake "$work/messages.json"
```

`--fake` 读取 JSON 数组，每项对应一轮 OpenAI 格式的 assistant 消息。`function.arguments` 使用 JSON 字符串。离线运行同样经过工具门禁和完成检查。

## 运行真实任务

用 `--home` 在子命令前指定私有状态目录。也可设置 `HARNESS_HOME`，缺省为 `~/.local/state/guarded-harness`。状态目录应在目标仓库外。所有后续命令须使用同一个目录。检查点、原始历史和 Diff 可能含有工作区内容，应限制访问，避免分享整个目录。

| 配置 | 用途 |
| --- | --- |
| `HARNESS_GATEWAY_URL` | 网关地址，默认 `http://127.0.0.1:28080`。不附加 `/v1`。远程部署建议使用 HTTPS。 |
| `HARNESS_GATEWAY_TOKEN` | 用安全方式注入的网关令牌。不得放入任务、测试命令或 TOML。 |
| `HARNESS_MODEL` | 网关支持的模型 ID。命令行 `--model` 优先于 TOML 的 `model`，再使用此环境变量。 |

```sh
harness run --kind understand --root /path/to/repo --task "解释订单价格的计算顺序"
harness run --kind repair --root /path/to/repo --config /path/to/trusted.toml \
  --task "修复折扣边界测试" --target target --regression all
```

Harness 只加载显式传入、位于目标仓库外的可信 TOML。下例中的测试模块、目录和命令请按实际仓库调整。使用参数数组配置命令，模型只能提交命令别名。允许执行的测试本身仍会运行仓库代码，处理不可信仓库时另用隔离环境。

```toml
writable = ["src"]
target = "target"
regression = ["all"]

[commands]
target = ["python", "-m", "pytest", "-q", "tests/test_shop.py::test_discount_boundary"]
all = ["python", "-m", "pytest", "-q"]

[limits]
rounds = 30
requests = 40
tools = 100
tokens = 100000
seconds = 1800
timeout = 120
repeat = 2
```

`--target` 选择原失败用例，默认别名为 `target`。`--regression` 可重复传入，覆盖配置中的回归范围。两处均未指定回归范围时使用允许的全部命令。

## 查询与审批

正常调用输出 JSON。请保存返回的 `run_id` 并在待审批时核对 `action_id`。下文使用 `$rid` 和 `$aid` 表示这两个值。退出码 0 仅代表此次命令执行成功，只有 `state` 为 `COMPLETED` 才表示任务通过。状态为 `FAILED`、`STOPPED` 时返回 1，命令或输入错误返回 2。

```sh
harness status "$rid"
harness approvals "$rid"
harness approve "$rid" "$aid" --reason "已审核目标文件和 Diff"
harness resume "$rid"
harness audit "$rid" --action-id "$aid"
```

approve 和 reject 均需填写非空 --reason。说明仅保存在本机审计中，不导出至 Langfuse。审批只对指定动作、参数和工作区版本生效。批准命令不会执行写入，恢复时再次核验。若不同意，改用 `harness reject "$rid" "$aid" --reason "请缩小变更范围"`。使用 `harness audit "$rid"` 查看全部审计事件，或用 `--tool-call-id` 按原工具调用 ID 筛选。

## 中断与人工核对

1. 执行 `harness inspect "$rid"` 查看异常、文件差异和已有证据。
2. 写入结果未知时，确认实际效果后，在以下两种互斥操作中选择一种。已生效使用 `harness resolve "$rid" "$aid" --applied --reason "已核对文件内容"`。未生效使用 `harness resolve "$rid" "$aid" --not-applied --reason "文件仍是原版本"`，再查看新的待批动作。核对本身不会执行写入。
3. 工作区变化时使用 `harness replan "$rid" --reason "接受新的工作区版本"`。旧审批和证据不能用于新计划。若同时存在未知结果，先核对再规划。
4. 确认状态允许继续后执行 `harness resume "$rid"`。无法确认时保持暂停，或执行 `harness cancel "$rid" --reason "无法核实外部变更"`。取消后保留历史记录。

## 通过 Collector 自动上报

在项目根目录执行 `./scripts/tracing.sh up`。脚本使用本机已有 Langfuse 项目凭据，启动追踪服务，创建全新的临时任务并查询 Langfuse。看到 `Verified` 后，当前项目的 `.venv` 已启用追踪，重新打开终端也会生效。

| 命令 | 检查范围 |
| --- | --- |
| `./scripts/tracing.sh check` | 只检查 Compose 合并配置、回环地址和 Collector 网络，不代表可用。 |
| `./scripts/tracing.sh up --live` | 应用容器配置，先验证无费用探针，再通过本机 Gateway 用真实模型读取临时样例。真实调用消耗模型额度。 |
| `./scripts/tracing.sh verify` | 不重建容器，单独验证 CLI → Collector → Langfuse。 |
| `./scripts/tracing.sh verify --live` | 在无费用探针通过后，用新进程验证自动启用、真实请求和网关的关联。 |

用例在临时目录创建文件，向 CLI 提交一次代码理解任务。验证程序仅对 Langfuse 做 GET 请求，检查相同 Trace ID、运行 ID、模型请求、工具节点、输入和输出。真实验证还需要所有请求对应的 Gateway GENERATION。每次通过后写入 `evidence/live/auto-probe.json` 或 `evidence/live/auto-real.json`，包含平台链接和请求标识。失败不会用旧证据充当本次结果。

启用标记为 `.venv/.guarded-tracing-enabled`，不含密钥。真实任务及其审批、恢复与取消操作自动发往本机 gRPC 端口 14317。普通 `--fake` 与只读状态查询默认保持离线。显式的 `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT` 或 `OTEL_EXPORTER_OTLP_ENDPOINT` 优先，可用 `OTEL_SDK_DISABLED=true` 关闭。Python 库直接使用时仍需显式配置 OTLP。重新创建虚拟环境后运行 verify 重新启用。Collector 暂时中断时，本地 JSONL 与审计仍可用，离线期间的 Trace 不承诺补发。

## Token 统计

`harness status <run_id>`、运行结果和 Langfuse 根节点的 `Output.token_usage` 提供运行累计用量。使用以下命令获取更详细的记录。

```sh
harness usage "$rid"
./scripts/tracing.sh usage "$trace_id"
```

第一条从本地运行状态读取，返回 `by_request`、已知累计值和未知请求 ID。第二条只读查询本机 Langfuse，适用于临时运行及已删除本地状态的历史 Trace。Trace ID 与 run_id 不可混用。

- `input_tokens` 包含缓存命中，`output_tokens` 包含推理。缓存命中和推理用量只作明细，不能再加到总量。
- `total_tokens` 优先使用网关总数。缺少总数时仅在输入、输出均有数值的情况下求和。缺失明细显示 null，未知总量另列已知累计数，避免低估消耗。
- 每个 Trace 只汇总 GENERATION，避免把嵌套的 HTTP 和 Harness 节点重复计入。历史 Langfuse 原生合计保留在 `langfuse_total`，可能含有重复的推理 Token。按 Trace 查询只统计当前这段运行，跨进程累计以本地 run_id 为准。
- 通过 `./scripts/tracing.sh up --live` 应用新配置，核对每次模型请求的输入、输出和总量，并显示缓存命中与推理 Token。普通 `verify` 无真实用量。

`cache_hit_pct` 和 `cache_miss_pct` 为命中和未命中百分比，保留两位小数。运行汇总先合计命中与输入，再相除。缺失计数、命中超过输入或输入为零时，比例返回 null。`uncached_input_tokens` 表示未命中的输入数量。回归来源 `regression_source` 区分用户显式指定（user）、项目配置（project）与白名单兜底（allowlist）。

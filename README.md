# Guarded Harness 操作手册

Guarded Harness 基于 [Hugging Face 的 smolagents](https://github.com/huggingface/smolagents) 开发，通过命令行让 Agent 阅读仓库或修复 Python 测试。[项目依赖](pyproject.toml)固定为 `smolagents==1.26.1`，无需修改上游源码。

[模型适配层](guarded_harness/model.py)继承 `ToolCallingAgent`，每轮调用一次 `agent.step()` 获取模型提出的动作。真实模型请求统一经过 Provider Gateway。[Harness 主循环](guarded_harness/harness.py)接管工具分派和多轮调度，负责权限检查、人工审批、沙箱执行、检查点恢复与最终验收。

| 我想做什么 | 从哪里开始 | 会调用真实模型吗 |
| --- | --- | --- |
| 第一次运行，确认环境可用 | [安装与离线试跑](#安装与离线试跑) | 不会 |
| 亲自审一次 Diff，批准后继续 | [手动审批演练](#手动审批演练) | 不会 |
| 让模型解释代码或修复失败测试 | [连接真实模型](#连接真实模型) | 会，使用模型额度 |
| 任务停住或进程退出了 | [按状态恢复](#按状态恢复) | 查询和审批不会，恢复可能会 |
| 查用量、审计或追踪 | [查看审计和用量](#查看审计和用量) · [验证 Langfuse](#验证-langfuse) | 查询不会，`--live` 会 |

**任务成功时，结果中会同时出现 `state=COMPLETED` 和 `reason=VERIFIED`。** 命令返回 0 也可能代表等待审批。`approve` 只保存决定，`resume` 才会继续执行。

已装好依赖的本机用户可直接激活环境，随后跳到[真实模型配置](#连接真实模型)。需要验证安装或练习审批时，使用下面的临时仓库。

## 安装与离线试跑

支持 macOS 和 Linux，使用 zsh 或 bash。需要 Python 3.11 及以上，建议 3.12。首次使用时克隆项目。已有工作副本时，进入项目根目录后从虚拟环境检查开始。

```sh
git clone https://github.com/TomYang1024/smolagents-harness.git
cd smolagents-harness
if [ ! -x .venv/bin/python ]; then
  uv venv --python 3.12
fi
source .venv/bin/activate
```

首次安装或依赖变更后执行下面这条命令。已有可用环境可跳过。安装需要 uv 和可用的包索引或缓存。

```sh
uv pip install -e './packages/observability-sdk[otel]' -e '.[dev]'
```

先跑一次不需要 Docker、网关或密钥的演示。输出写入新临时目录，避免覆盖已有验收记录。

```sh
harness --help
demo_out=$(mktemp -d)
python scripts/demo.py --out "$demo_out"
printf '演示结果目录 %s\n' "$demo_out"
python -c 'import json,sys; print(json.load(open(sys.argv[1]))["result"]["answer"])' "$demo_out/run.json"
```

正常会看到 `COMPLETED, 10 calls, 2 distinct writes`。脚本用固定的模型回复和测试审批，在一次性仓库里实际改文件、运行 pytest、退出并恢复。`run.json` 包含结果和测试证据，`recovery.json` 记录各次命令，`audit.jsonl` 与 `events.jsonl` 分别保存业务审计和运行日志。演示退出后目标仓库与状态库会清理。要手动操作，请使用下一节。

## 手动审批演练

### 1. 准备可重复的样例

在同一终端依次执行。本例保留临时仓库和状态库，方便你在每次写入前后核对文件。打印出的 `work` 路径可用于切换终端后继续。

```sh
work=$(mktemp -d)
printf 'work=%s\n' "$work"
python - "$work" <<'PY'
import json, sys
from pathlib import Path
from scripts.demo import BEFORE, TEST, script

work = Path(sys.argv[1])
repo = work / "repo"
(repo / "src").mkdir(parents=True)
(repo / "src/price.py").write_text(BEFORE, encoding="utf-8")
(repo / "test_price.py").write_text(TEST, encoding="utf-8")
(work / "messages.json").write_text(json.dumps(script()), encoding="utf-8")
PY
```

### 2. 发起修复并查看待批内容

```sh
harness --home "$work/state" run \
  --root "$work/repo" --kind repair \
  --task '修复满 100 打九折的价格计算，验证边界和完整回归。' \
  --config examples/repair.toml --fake "$work/messages.json" \
  > "$work/run.json"

rid=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["run_id"])' "$work/run.json")
harness --home "$work/state" status "$rid"
harness --home "$work/state" approvals "$rid" > "$work/review.json"
python -c 'import json,sys; print(json.load(open(sys.argv[1]))["diff"])' "$work/review.json"
aid=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["action_id"])' "$work/review.json")
```

此时应为 `WAITING_APPROVAL`。检查目标是 `src/price.py`，原文件还没改。第一版提案把 `> 100` 改成 `>= 100`，但仍固定减 10。演练故意保留这个错误，让你观察回归测试怎样发现问题。

### 3. 只在认可当前 Diff 后批准

以下命令仅用于这个临时样例。用 `cat` 确认批准后、恢复前文件仍是原内容。

```sh
harness --home "$work/state" approve "$rid" "$aid" --reason '仅在临时样例验证边界修复及后续回归'
cat "$work/repo/src/price.py"
harness --home "$work/state" resume "$rid"
```

第一次恢复后，边界用例通过，但金额 200 的回归用例失败。任务会再次进入 `WAITING_APPROVAL`。这次的 `action_id` 已更换，原批准不能复用。

```sh
harness --home "$work/state" approvals "$rid" > "$work/review.json"
python -c 'import json,sys; print(json.load(open(sys.argv[1]))["diff"])' "$work/review.json"
aid=$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["action_id"])' "$work/review.json")
```

确认第二份 Diff 使用 `amount * 9 // 10` 计算九折，再执行以下操作。

```sh
harness --home "$work/state" approve "$rid" "$aid" --reason '已核对九折计算和授权文件'
harness --home "$work/state" resume "$rid"
harness --home "$work/state" inspect "$rid" > "$work/final.json"
python - "$work/final.json" <<'PY'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f:
    run = json.load(f)
print(run["state"], run["reason"])
for item in run["evidence"]:
    if item["type"] == "test":
        print(item["name"], "退出码", item["exit_code"], "失败用例", item["failed"])
PY
```

预期最终状态为 `COMPLETED`。在 `evidence` 中应能看到最初失败、两次不同的源码变更以及最后的原用例和回归通过记录。已完成的任务无需再次 `resume`。

**拒绝分支**只在待批阶段使用。如果已经完成上面的演练，跳过这一步。要重试拒绝流程，重新从第 1 步创建样例。

```sh
harness --home "$work/state" reject "$rid" "$aid" --reason '只处理边界仍会算错其他金额'
```

拒绝后可用 `resume` 把决定反馈给模型，也可用 `cancel` 结束。固定脚本只用于演练，无法根据拒绝理由动态改写方案。

## 连接真实模型

真实请求统一访问 Provider Gateway。模型会收到任务描述、读取的文件内容及工具结果。先确认仓库允许发送到所选模型服务，测试命令只用于可信或另行隔离的仓库。

### 1. 检查或启动网关

已有网关时先检查就绪状态。正常应直接返回 HTTP 200 和 `{"status":"ready"}`。地址只填服务根地址，不追加 `/v1`。

```sh
export HARNESS_GATEWAY_URL=http://127.0.0.1:28080
curl --noproxy '*' --max-time 5 -sS -w '\nHTTP %{http_code}\n' \
  "$HARNESS_GATEWAY_URL/health/ready"
```

若本机网关未启动，先确认 Docker 引擎可用、同级 `../provider-model` 仓库已配置模型厂商凭据，并且 Docker Compose 支持 `!override`。仓库在其他位置时先设置 `PROVIDER_MODEL_DIR` 为其绝对路径。

```sh
./scripts/gateway.sh check
./scripts/gateway.sh up
```

`check` 仅检查配置。`up` 可能重建 Gateway，映射 `127.0.0.1:28080 → 容器 8080`，不重建其他服务。出现 HTTP 308、HTML 或非预期 JSON 时，先核对端口归属，不要发送令牌。

### 2. 在当前终端加载客户端配置

仅当网关令牌由上述脚本生成时使用此段。已有自定义认证时，直接通过本机凭据管理方式注入 `HARNESS_GATEWAY_TOKEN`。不要将厂商 API Key 当成网关令牌，也不要打印密钥。

```sh
export HARNESS_MODEL=deepseek-flash
if [ -s .env.gateway.local ]; then
  export HARNESS_GATEWAY_TOKEN="$(sed -n 's/^GATEWAY_API_KEYS=//p' .env.gateway.local)"
fi
test -n "${HARNESS_GATEWAY_TOKEN:-}" && echo '已加载网关令牌' || echo '请先配置网关令牌'
```

模型 ID 必须在网关中启用。优先级为 `--model`、TOML 的 `model`、`HARNESS_MODEL`。希望首次真实任务就能在 Langfuse 查看时，先完成[追踪配置](#验证-langfuse)。

### 3. 发起真实代码理解任务

下例仅把本项目的 `guarded_harness/` 作为目标。可替换成允许模型读取的项目目录。后续命令沿用同一个状态目录。

```sh
export HARNESS_HOME="$HOME/.local/state/guarded-harness"
harness run --kind understand --root "$PWD/guarded_harness" \
  --task '解释 Gate 如何处理连续的相同工具调用。请先读取 gate.py，再引用文件路径和行号或符号名。'
```

检查输出的 `answer`、`references` 和 `state`。Harness 能核对引用位置是否存在和是否实际读过，结论与代码语义是否一致仍需人工判断。真实任务不要添加 `--fake`。需要查看本次消耗时，把返回的 `run_id` 传给 `harness usage`。

### 4. 在自己的仓库修复测试

把下例中的仓库路径、文件名和用例名改成项目的实际值。使用一次性配置目录，保持配置和 `HARNESS_HOME` 都在目标仓库外。目标项目的依赖必须能在选定的 Python 环境中导入。

```sh
repo=/absolute/path/to/your-repo
cfg_dir=$(mktemp -d)
cat > "$cfg_dir/repair.toml" <<'TOML'
writable = ["src"]
target = "boundary"
regression = ["suite"]

[commands]
boundary = ["python", "-m", "pytest", "-q", "tests/test_price.py::test_boundary"]
suite = ["python", "-m", "pytest", "-q"]
TOML

harness run --kind repair --root "$repo" \
  --config "$cfg_dir/repair.toml" \
  --task '先用 boundary 复现失败，只修改授权的业务源码，再重跑 boundary 和 suite。'
```

- 模型只能选择已配置的命令别名。`--target` 指定原失败用例，`--regression` 可以重复指定。回归范围依次取用户选项、项目配置、允许的全部测试别名。
- 只允许审批后写入授权范围内的业务 `.py` 文件。目标仓库的测试、预期值和测试配置受保护。测试本身有误时，核对冲突后再决定是否重新规划。
- 验收需要失败基线、实际源码 Diff 和最后一次修改后的通过证据。使用 `pytest` 或 `python -m pytest` 生成 JUnit 记录，跳过原用例或只返回退出码 0 都不能证明修复成功。
- 模型可读写的路径受限。测试代码仍以当前系统用户身份运行，处理不可信仓库时应使用独立容器或其他操作系统级隔离。

默认每次任务最多 30 轮、40 次模型请求、100 次工具调用、100,000 Token、30 分钟有效运行时间。等待审批期间暂停计时，恢复后保留累计消耗。单次工具超时默认为 120 秒，连续相同调用在第三次拦截。需要调整时，在启动前修改外部 TOML 的 [limits 配置](docs/cli.md#运行真实任务)。

## 按状态恢复

创建任务后，标准错误流会先打印 `run_id`，方便在另一个终端查询或取消。标准输出随后给出完整 JSON。退出码 1 表示任务进入 `FAILED` 或 `STOPPED`，退出码 2 表示命令参数、状态冲突或环境错误。请保存运行 ID 和状态目录。默认目录为 `~/.local/state/guarded-harness`。切换终端后先重新激活虚拟环境，真实任务还要重新加载网关配置。

下面使用普通任务的默认状态目录。把 `rid` 和 `aid` 换成当前运行返回的值，切勿直接使用历史示例 ID。手动演练使用了 `--home "$work/state"`，继续演练时需要在每条命令的子命令之前带上同一参数。

```sh
rid='替换为 run_id'
aid='替换为 action_id'
harness status "$rid"
harness inspect "$rid"
```

| `state` | 怎么处理 |
| --- | --- |
| `WAITING_APPROVAL` | 执行 `harness approvals "$rid"` 查看路径、风险和 Diff。批准或拒绝后再恢复。 |
| `READY` | 执行 `harness resume "$rid"`。已批准的动作仍会重新检查工作区和预算。 |
| `RUNNING` | 正在执行时用 `status` 查询。确认原进程已经退出后才执行 `resume`。 |
| `UNKNOWN_RESULT` | 写入可能已生效，先检查文件，再按下方命令人工核对。不要直接重试。 |
| `REVIEW` | 工作区变化或测试预期冲突。核查 `changed`、`test_issue` 和实际文件后决定重新规划或取消。 |
| `PAUSED` | 查看 `reason`，恢复审计存储等依赖后再执行 `resume`。 |
| `COMPLETED` | 查看证据和最终答案。 |
| `FAILED`、`STOPPED`、`CANCELLED` | 已结束。检查原因，解决问题后新建任务。 |

**审批与恢复**

批准和拒绝二选一，每次决定都要有非空理由。只批准当前审核过的动作。

```sh
harness approve "$rid" "$aid" --reason '已核对目标路径和修改内容'
harness resume "$rid"
```

如需拒绝，执行 `harness reject "$rid" "$aid" --reason '请缩小变更范围'`。拒绝后该动作不能再次获批。

**写入结果未知时**，仅选择符合实际情况的一条命令。确认已生效后用 `resume` 继续，原写入会被跳过。确认未生效则重新查询待审批动作。若工作区同时改变，先处理未知结果。

```sh
harness resolve "$rid" "$aid" --applied --reason '当前文件与提案一致'
```

```sh
harness resolve "$rid" "$aid" --not-applied --reason '文件仍为原版本'
```

**重新规划或终止**

`replan` 只适用于 `REVIEW`，会使旧证据及审批失效，已用预算保留。无法确认时可直接取消，保留历史记录。

```sh
harness replan "$rid" --reason '已核对工作区变化，基于当前版本重新规划'
harness resume "$rid"
```

```sh
harness cancel "$rid" --reason '终止本次运行并保留历史'
```

## 查看审计和用量

`run_id` 标识整次任务，`action_id` 标识可审批的动作，`toolCallId` 对应模型原始调用。`trace_id` 标识一次追踪，跨进程恢复可能产生多个 Trace。

```sh
harness audit "$rid" --action-id "$aid" | python -m json.tool
harness usage "$rid" | python -m json.tool
```

- `token_usage` 为整次运行汇总，`by_request` 为逐次明细。缓存命中率按 **总命中输入 Token ÷ 总输入 Token × 100%** 计算。例如 1,152 ÷ 1,518 = 75.89%。缓存已包含在输入中，推理已包含在输出中，两者都不重复加到总量。
- 缺少用量时查 `unknown_request_ids`。缺失明细或分母为零时，相关比例为 `null`。
- 状态目录中的 `runs.sqlite3` 保存检查点与只追加审计，`events.jsonl` 用于排查运行过程。数据库未加密，可能包含原始上下文、源码和工具输出，不要直接上传或分享整个目录。

## 验证 Langfuse

已部署的本机环境可直接执行 `./scripts/tracing.sh verify`。首次启动需先准备与网关相同的 Compose 项目。

| 服务 | 本机地址 | 用途 |
| --- | --- | --- |
| Provider Gateway | `http://127.0.0.1:28080` | 真实模型入口 |
| [Langfuse](http://127.0.0.1:13000) | `http://127.0.0.1:13000` | 登录、创建项目、查看 Trace |
| Collector | `127.0.0.1:14317` / `127.0.0.1:14318` | OTLP gRPC / HTTP |
| [Jaeger](http://127.0.0.1:16686) | `http://127.0.0.1:16686` | 交叉核对服务调用 |

1. 执行 `./scripts/tracing.sh check` 检查映射，再执行 `./scripts/tracing.sh up` 启动。首次尚无项目密钥时，服务可先启动，末尾的认证检查会提示缺少配置。
2. 在 [Langfuse 本机注册页](http://127.0.0.1:13000/auth/sign-up) 创建账号，登录后创建项目及项目 API Keys。已有本机项目可直接使用。
3. 执行 `./scripts/tracing.sh configure`，按提示输入完整的 Public Key 和 Secret Key。输入隐藏，配置保存在 `.env.langfuse.local`，请勿提交。若原部署已配好 `LANGFUSE_OTLP_AUTH`，可按[部署说明](migration/README.md)使用现有认证。
4. 执行以下两种验证之一。只有从 Langfuse 回读到匹配的新 Trace 才会输出 `Verified`。

```sh
./scripts/tracing.sh verify
```

```sh
./scripts/tracing.sh verify --live
```

第一条只跑无费用探针。第二条先跑探针，再调用真实模型读取临时样例，消耗模型额度。两次验证都通过时会得到两个链接，第二个链接对应真实模型。脚本会更新 `evidence/live/auto-probe.json` 和相应的 `auto-real.json`。验证使用临时状态库，结束后用 Trace ID 查询，普通任务仍可按运行 ID 查询。

打开链接，检查 `harness.run` 的 `Input`、`Output.token_usage` 和下级模型、工具节点。无费用探针通过后，同一虚拟环境的真实 CLI 任务自动开启本机追踪。重建虚拟环境后需再次验证。查询既有 Trace 时执行 `./scripts/tracing.sh usage <trace_id>`，使用链接末尾的 32 位 ID。

## 常见问题

| 现象 | 排查与处理 |
| --- | --- |
| `harness: command not found` | 在项目根目录执行 `source .venv/bin/activate`，或直接使用 `.venv/bin/harness`。 |
| 找不到运行或提示 `unknown run id` | 检查 `--home`、`HARNESS_HOME` 和 `run_id` 是否与创建时一致。`--home` 优先于环境变量。 |
| 网关提示 `401` 或 `GATEWAY_CONFIG` | 检查网关令牌、模型 ID 和服务地址。不要在地址后加 `/v1`，也不要把 Langfuse 密钥传给 Gateway。 |
| 端口冲突或启动后连接失败 | 检查 Docker 是否运行及端口归属。修改映射后需按新配置重建对应服务，单纯重启不会更改映射。 |
| `WORKSPACE_CHANGED` 或审批失效 | 检查仓库变化，旧审批不能用于新版本。按上方人工核对流程操作。 |
| `LIMIT_*` | 使用 `status` 核对上限和消耗。总预算耗尽会停止任务，调整配置后新建运行。 |
| 看到 `COMPLETED` 但没有 Trace | 确认是启用了追踪的真实任务，执行 `./scripts/tracing.sh verify`。外部追踪故障允许降级，本地仍可查审计。 |
| `Input` 或 `Output` 为空、Token 统计有差异 | 检查是否是旧 Trace，更新 Collector 规则后执行 `./scripts/tracing.sh up --live` 验证新运行。 |

## 测试与维护

```sh
pytest -q
pytest -q packages/observability-sdk/tests
TEST_WHEEL=1 pytest -q packages/observability-sdk/tests
recovery_out=$(mktemp -d)
python scripts/recovery_probe.py --out "$recovery_out"
printf '恢复证据目录 %s\n' "$recovery_out"
```

SDK 默认跳过独立安装测试，设置 `TEST_WHEEL=1` 后才会执行该项，需要 uv 及依赖缓存或网络。恢复脚本在临时仓库中实际写入并强制退出子进程，用脚本化的操作员决定验证恢复后不会重复写入。测试输出目录与演练目录都可在核对完证据后自行清理。

如需把独立 SDK 迁移到相邻的 `provider-model`，先运行 `./scripts/migrate-provider.sh check`。该命令仅做预检，出现“预检通过”表示补丁可以应用。确认要修改目标工作树后再执行 `./scripts/migrate-provider.sh apply`，已应用时可用 `./scripts/migrate-provider.sh verify` 单独复验。日常使用 Harness 不需要重复迁移。

## 参考资料

- [CLI 详细参数与预算](docs/cli.md) · [测试修复示例配置](examples/repair.toml)
- [需求与验收标准](guarded-harness.md)
- [SDK 使用说明](packages/observability-sdk/README.md) · [相邻仓库迁移与部署](migration/README.md)
- [运行入口](guarded_harness/harness.py) · [审批恢复](guarded_harness/checkpoint.py) · [状态和审计事务](guarded_harness/state_store.py) · [完成检查](guarded_harness/completion.py)
- 本地查看函数说明可执行 `python -m pydoc guarded_harness.harness.Harness`。

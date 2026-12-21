#!/bin/sh
# 只迁移相邻工作树中的 SDK 和调用方。保留用户的暂存区，不创建提交或重启服务。
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)
target=${PROVIDER_MODEL_DIR:-"$root/../provider-model"}
patch="$root/migration/provider-model.patch"
mode=${1:-check}
case "$mode" in
    check|apply|verify) ;;
    *) echo 'Usage: migrate-provider.sh [check|apply|verify]' >&2; exit 2 ;;
esac
cd "$target"
[ -d provider_sdk ] && [ -d provider_gateway ] && [ -f packages/agent-tools/pyproject.toml ] ||
    { echo '无法确认 provider-model 工作树，未修改文件。' >&2; exit 1; }

# 反向预检只检查补丁是否已经完整应用。部分应用或有冲突时不强制覆盖。
if git apply --reverse --check "$patch" 2>/dev/null; then
    echo 'SDK 迁移补丁已应用。'
else
    git apply --check "$patch"
    echo '补丁预检通过，当前工作树未应用。'
    case "$mode" in
        check) exit 0 ;;
        verify) exit 1 ;;
        apply)
            [ -w . ] && [ -w packages ] ||
                { echo '当前环境无法写入 provider-model，原工作树未修改。' >&2; exit 1; }
            git apply "$patch"
            ;;
    esac
fi
git apply --reverse --check "$patch"
diff -qr -x '__pycache__' -x '.*' "$root/packages/observability-sdk/observability_sdk" \
    packages/observability-sdk/observability_sdk
[ "$mode" != check ] || exit 0

# 复验时明确使用当前源码，避免读取虚拟环境里残留的旧版模块。
py="$PWD/.venv/bin/python"
[ -x "$py" ] || { echo '缺少 provider-model/.venv/bin/python，无法复验。' >&2; exit 1; }
export PYTHONPATH="$PWD:$PWD/packages/agent-tools:$PWD/packages/observability-sdk"
export PYTHONDONTWRITEBYTECODE=1 LITELLM_LOCAL_MODEL_COST_MAP=True
uv lock --check --offline
"$py" -m pytest -q -p no:cacheprovider \
    tests/unit/test_observability.py tests/unit/test_usage_hook.py \
    tests/unit/test_config_and_isolation.py tests/integration/test_gateway.py \
    tests/integration/test_observability_link.py
cd packages/agent-tools
"$py" -m pytest -q -p no:cacheprovider tests/test_observability.py tests/test_log_modes.py tests/test_audit.py
"$py" -m pytest -q -p no:cacheprovider tests/test_packaging.py -m packaging \
    -k 'core_install_has_no_optional_dependencies or artifacts_contain_only_the_package'
echo "SDK 源码迁移检查和兼容测试通过。目标目录 $target"

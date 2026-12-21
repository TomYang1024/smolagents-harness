#!/bin/sh
# 在原 Compose 项目启动追踪服务，保留已运行的 Gateway。
set -eu
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)
cd "${PROVIDER_MODEL_DIR:-"$root/../provider-model"}"
mode=${1:-check}
testmode=${2:-}
case "$mode:$testmode" in usage:*|*:|*:--live) ;; *) echo "Expected --live or no second option" >&2; exit 2 ;; esac
export LANGFUSE_PORT=${LANGFUSE_PORT:-13000}
export HARNESS_IO_CONFIG="$root/migration/otel-io.yaml"
# 用配置文件校验值触发容器更新，避免只改挂载内容却未重载 Collector。
HARNESS_IO_REVISION=$(cksum < "$HARNESS_IO_CONFIG" | awk '{print $1}')
export HARNESS_IO_REVISION
authfile="$root/.env.langfuse.local"
if [ "$mode" = configure ]; then
  python3 "$root/scripts/tracing_config.py" "$authfile"
  mode=up
fi
if [ -f "$authfile" ]; then
  LANGFUSE_OTLP_AUTH=$(sed -n 's/^LANGFUSE_OTLP_AUTH=//p' "$authfile")
  export LANGFUSE_OTLP_AUTH
fi
# 只把项目认证交给本机查询脚本。usage 仅回读，--live 额外发起真实模型请求。
verify_trace() {
  if [ ! -x "$root/.venv/bin/python" ]; then
    echo "Please install the Harness virtual environment first." >&2
    exit 1
  fi
  if [ -z "${LANGFUSE_OTLP_AUTH:-}" ] && [ -f .env ]; then
    LANGFUSE_OTLP_AUTH=$("$root/.venv/bin/python" -c 'from dotenv import dotenv_values; print(dotenv_values(".env",interpolate=False).get("LANGFUSE_OTLP_AUTH") or "")')
    export LANGFUSE_OTLP_AUTH
  fi
  if [ "$mode" = usage ]; then
    "$root/.venv/bin/python" "$root/scripts/trace_usage.py" "$testmode"
  elif [ "$testmode" = --live ]; then
    "$root/.venv/bin/python" "$root/scripts/trace_probe.py" --live
  else
    "$root/.venv/bin/python" "$root/scripts/trace_probe.py"
  fi
}
set -- -p provider-gateway -f compose.yaml -f compose.langfuse.yaml -f "$root/migration/compose.tracing.yaml"
case "$mode" in
  check)
    docker compose "$@" config --format json | python3 -c '
import json,sys
services=json.load(sys.stdin)["services"]
assert services["langfuse-web"]["environment"]["HOSTNAME"]=="0.0.0.0"
assert {"telemetry","otlp-host"} <= services["otel-collector"]["networks"].keys()
collector=services["otel-collector"]
assert "--config=file:/etc/otelcol/gateway-io.yaml" in collector["command"]
assert {v["target"] for v in collector["volumes"]} >= {"/etc/otelcol/config.yaml","/etc/otelcol/gateway-io.yaml"}
for name in ("langfuse-web","otel-collector"):
    for p in services[name]["ports"]:
        assert p["host_ip"]=="127.0.0.1"
        print(name, str(p["published"])+" -> "+str(p["target"]))
'
    ;;
  verify|usage) verify_trace ;;
  up)
    docker compose "$@" up -d langfuse-web langfuse-worker otel-collector
    tries=0
    until curl --noproxy '*' -fsS --max-time 5 "http://127.0.0.1:${LANGFUSE_PORT}/api/public/health" 2>/dev/null |
        python3 -c 'import json,sys; sys.exit(json.load(sys.stdin).get("status") != "OK")' 2>/dev/null
    do
      tries=$((tries+1))
      if [ "$tries" -ge 30 ]; then
        echo "Langfuse not ready. Check langfuse-web logs." >&2
        exit 1
      fi
      sleep 2
    done
    echo "Langfuse ready on http://127.0.0.1:$LANGFUSE_PORT"
    docker compose "$@" exec -T langfuse-worker node -e 'fetch("http://langfuse-web:3000/api/public/health").then(r=>r.json()).then(d=>{if(d.status!=="OK")process.exit(1); console.log("Telemetry network ready")}).catch(()=>process.exit(1))'
    verify_trace
    ;;
  *) echo "usage: $0 [check|configure|up|verify] [--live] or $0 usage TRACE_ID" >&2; exit 2 ;;
esac

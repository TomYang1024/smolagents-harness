#!/bin/sh
# 只重建 Gateway，保留依赖服务和持久化数据卷。
set -eu
umask 077
root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd -P)
project=${PROVIDER_MODEL_DIR:-"$root/../provider-model"}
cd "$project"
case "${1:-up}" in
  check|up) ;;
  *) echo "usage: $0 [check|up]" >&2; exit 2 ;;
esac
export HARNESS_GATEWAY_ENV="$root/.env.gateway.local"
if [ "${1:-up}" = check ]; then
  # 仅检查端口与就绪路径，不打印认证信息，也不启动服务。
  export HARNESS_GATEWAY_ENV="$project/.env"
else
  docker info --format '{{.ServerVersion}}' >/dev/null
  if [ ! -e "$HARNESS_GATEWAY_ENV" ]; then
    # 保留已有网关认证，避免把厂商密钥复制到客户端配置。
    if grep -Eq '^[[:space:]]*(export[[:space:]]+)?GATEWAY_API_KEYS(_FILE)?[[:space:]]*=' .env; then
      (set -C; : > "$HARNESS_GATEWAY_ENV")
    else
      key=${HARNESS_GATEWAY_TOKEN:-$(openssl rand -hex 32)}
      case "$key" in
        *[!A-Za-z0-9._-]*|'') echo 'Use GATEWAY_API_KEYS in the provider project for custom tokens.' >&2; exit 1 ;;
      esac
      (set -C; printf 'GATEWAY_API_KEYS=%s\n' "$key" > "$HARNESS_GATEWAY_ENV")
      unset key
    fi
  fi
fi
set -- "${1:-up}" -p provider-gateway -f compose.yaml -f compose.langfuse.yaml -f "$root/migration/compose.local.yaml"
mode=$1
shift
if [ "$mode" = check ]; then
  docker compose "$@" config --format json | python3 -c '
import json,sys
svc=json.load(sys.stdin)["services"]["provider-gateway"]
p=svc["ports"]
assert len(p)==1 and (p[0]["host_ip"],str(p[0]["published"]),p[0]["target"])==("127.0.0.1","28080",8080)
assert "8080/health/ready" in str(svc["healthcheck"])
print("provider-gateway 127.0.0.1:28080 -> 8080; internal readiness on 8080")
'
else
  docker compose "$@" up -d --no-deps --wait --wait-timeout 90 provider-gateway
  curl --noproxy '*' --fail --silent --show-error --max-time 5 http://127.0.0.1:28080/health/ready |
    python3 -c 'import json,sys; assert json.load(sys.stdin).get("status")=="ready"; print("Gateway ready on 127.0.0.1:28080")'
fi

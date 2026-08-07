set -euo pipefail

PROJECT_ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$PROJECT_ROOT"

UPSTREAM_URL="${ANTHROPIC_BASE_URL:-${BASE_URL:-}}"
BRIDGE="${ACTIVE_SWE_API_TUNNEL_BRIDGE:-./active_swe/bin}"
AUDIT_LOG=""

usage() {
  echo "usage: BASE_URL=<url> bash scripts/with_api_tunnel.sh [--upstream-url URL] [--bridge PATH] [--audit-log PATH] -- COMMAND [ARG ...]" >&2
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --upstream-url)
      UPSTREAM_URL="${2:-}"
      shift 2
      ;;
    --bridge)
      BRIDGE="${2:-}"
      shift 2
      ;;
    --audit-log)
      AUDIT_LOG="${2:-}"
      shift 2
      ;;
    --)
      shift
      break
      ;;
    *)
      usage
      exit 2
      ;;
  esac
done

if [ -z "$UPSTREAM_URL" ] || [ "$#" -eq 0 ]; then
  usage
  exit 2
fi
if [ ! -e "$BRIDGE" ]; then
  echo "API tunnel bridge file or bundle directory was not found" >&2
  exit 2
fi
if [ -f "$BRIDGE" ] && [ ! -x "$BRIDGE" ]; then
  echo "API tunnel bridge is not executable" >&2
  exit 2
fi

TUNNEL_DIR="$(mktemp -d)"
TUNNEL_SOCKET="$TUNNEL_DIR/model-api.sock"
TUNNEL_READY="$TUNNEL_DIR/ready.json"
TUNNEL_LOG="$TUNNEL_DIR/tunnel.log"
TUNNEL_PID=""

cleanup_tunnel() {
  if [ -n "$TUNNEL_PID" ] && kill -0 "$TUNNEL_PID" 2>&-; then
    kill "$TUNNEL_PID" 2>&- || true
    wait "$TUNNEL_PID" 2>&- || true
  fi
  if [ -d "$TUNNEL_DIR" ]; then
    rm -r -- "$TUNNEL_DIR"
  fi
}
trap cleanup_tunnel EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

TUNNEL_ARGS=(
  --socket "$TUNNEL_SOCKET"
  --upstream-url "$UPSTREAM_URL"
  --ready-file "$TUNNEL_READY"
)
if [ -n "$AUDIT_LOG" ]; then
  TUNNEL_ARGS+=(--audit-log "$AUDIT_LOG")
fi
python3 -u scripts/api_egress_tunnel.py "${TUNNEL_ARGS[@]}" \
  >"$TUNNEL_LOG" 2>&1 &
TUNNEL_PID=$!

for _attempt in $(seq 1 100); do
  if [ -S "$TUNNEL_SOCKET" ] && [ -f "$TUNNEL_READY" ]; then
    break
  fi
  if ! kill -0 "$TUNNEL_PID" 2>&-; then
    echo "model API tunnel failed to start" >&2
    exit 1
  fi
  sleep 0.1
done
if [ ! -S "$TUNNEL_SOCKET" ] || [ ! -f "$TUNNEL_READY" ]; then
  echo "timed out waiting for model API tunnel" >&2
  exit 1
fi

export ACTIVE_SWE_API_TUNNEL_SOCKET="$TUNNEL_SOCKET"
export ACTIVE_SWE_API_TUNNEL_BRIDGE="$BRIDGE"
export API_TUNNEL_SOCKET="$TUNNEL_SOCKET"
export API_TUNNEL_BRIDGE="$BRIDGE"
export ANTHROPIC_BASE_URL="$UPSTREAM_URL"
export BASE_URL="$UPSTREAM_URL"
"$@"

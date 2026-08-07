set -euo pipefail

PROJECT_ROOT="$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$PROJECT_ROOT"

SOURCE="scripts/api_socket_bridge.go"
OUTPUT="${1:-./.tools/network/active-swe-api-socket-bridge}"
GO_BIN="${GO:-go}"

if ! command -v "$GO_BIN" >&- 2>&-; then
  echo "ERROR: Go is required to build the static API socket bridge" >&2
  exit 2
fi

mkdir -p "$(dirname -- "$OUTPUT")"
TMP_OUTPUT="$(mktemp "$(dirname -- "$OUTPUT")/.api-socket-bridge.XXXXXX")"
cleanup_build() {
  rm -f -- "$TMP_OUTPUT"
}
trap cleanup_build EXIT INT TERM

CGO_ENABLED=0 GOOS=linux GOARCH="${GOARCH:-amd64}" \
  "$GO_BIN" build -trimpath -ldflags="-s -w -buildid=" -o "$TMP_OUTPUT" "$SOURCE"
chmod 0755 "$TMP_OUTPUT"
mv -- "$TMP_OUTPUT" "$OUTPUT"
trap - EXIT INT TERM

echo "API socket bridge built"

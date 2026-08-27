#!/usr/bin/env bash
# Run cliproxy model arms in parallel (separate configs + docker names per model).
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PWD}/.venv/bin/python"
LOG_DIR="${HOME}/Documents/prime-agent-test"
mkdir -p "$LOG_DIR"

launch() {
  local model="$1" config="$2"
  local log="${LOG_DIR}/bench-10m-${model}.log"
  echo "Starting ${model} (${config}) -> ${log}"
  nohup "$PY" scripts/prime_recorded_pilot.py --config "$config" > "$log" 2>&1 &
  echo "  pid $!"
}

launch dsv4-vision-max config/prime-pilot-bench-dsv4-vision-10m.json
launch glm53-max config/prime-pilot-bench-glm53-10m.json
launch dsv4-pro-max config/prime-pilot-bench-dsv4-pro-10m.json
echo "Parallel arms launched."

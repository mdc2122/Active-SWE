# Pull and validate Docker images declared in a JSONL file.
# Usage: bash scripts/download_images.sh <JSONL> [concurrency] [limit] [report.json]

set -euo pipefail

JSONL_FILE="${1:-}"
CONCURRENCY="${2:-4}"
LIMIT="${3:-0}"
REPORT_FILE="${4:-}"

if [ ! -f "$JSONL_FILE" ]; then
    echo "JSONL file does not exist" >&2
    echo "Usage: bash scripts/download_images.sh <JSONL> [concurrency] [limit] [report.json]" >&2
    exit 1
fi

python3 - "$JSONL_FILE" "$CONCURRENCY" "$LIMIT" "$REPORT_FILE" <<'PY'
from __future__ import annotations

import concurrent.futures
import json
import posixpath
import subprocess
import sys
from pathlib import Path
from typing import Any


input_path = Path(sys.argv[1])
try:
    concurrency = int(sys.argv[2])
    limit = int(sys.argv[3])
except ValueError as exc:
    raise SystemExit("concurrency and limit must be integers") from exc
if concurrency < 1 or limit < 0:
    raise SystemExit("concurrency must be positive and limit must be non-negative")
report_path = Path(sys.argv[4]) if sys.argv[4] else None


def load_images() -> list[str]:
    images: list[str] = []
    seen: set[str] = set()
    with input_path.open(encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise SystemExit(f"invalid JSON on input line {line_number}") from exc
            image = row.get("image") if isinstance(row, dict) else None
            if not isinstance(image, str) or not image.strip():
                continue
            image = image.strip()
            if image in seen:
                continue
            seen.add(image)
            images.append(image)
            if limit and len(images) >= limit:
                break
    return images


def inspect(image: str) -> tuple[dict[str, Any] | None, str]:
    try:
        process = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None, "inspect_failed"
    if process.returncode:
        return None, "not_local"
    try:
        payload = json.loads(process.stdout)
    except json.JSONDecodeError:
        return None, "invalid_inspect_output"
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], dict):
        return None, "invalid_inspect_output"
    return payload[0], ""


def validate_metadata(metadata: dict[str, Any]) -> str:
    config = metadata.get("Config")
    workdir = config.get("WorkingDir") if isinstance(config, dict) else None
    if not isinstance(workdir, str) or not posixpath.isabs(workdir):
        return "invalid_workdir"
    if metadata.get("Architecture") not in {"amd64", "arm64"}:
        return "unsupported_architecture"
    return ""


def process_image(image: str) -> dict[str, Any]:
    metadata, reason = inspect(image)
    status = "skip"
    if metadata is None:
        try:
            pull = subprocess.run(
                ["docker", "pull", image],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3600,
            )
        except OSError:
            return {"image": image, "status": "failed", "reason": "docker_unavailable"}
        except subprocess.TimeoutExpired:
            return {"image": image, "status": "failed", "reason": "pull_timeout"}
        if pull.returncode:
            return {"image": image, "status": "failed", "reason": "pull_failed"}
        status = "pulled"
        metadata, reason = inspect(image)
        if metadata is None:
            return {"image": image, "status": "failed", "reason": reason or "inspect_failed"}
    invalid = validate_metadata(metadata)
    if invalid:
        return {"image": image, "status": "failed", "reason": invalid}
    return {
        "image": image,
        "status": status,
        "architecture": metadata.get("Architecture"),
        "digest_pinned": "@sha256:" in image,
    }


images = load_images()
if not images:
    raise SystemExit("No usable image field found in the JSONL file")

try:
    docker_info = subprocess.run(
        ["docker", "info"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=60,
    )
except (OSError, subprocess.TimeoutExpired) as exc:
    raise SystemExit("Docker CLI or daemon is unavailable") from exc
if docker_info.returncode:
    raise SystemExit("Docker CLI or daemon is unavailable")

print(f"Pulling and validating {len(images)} images (concurrency={concurrency})...")
results: list[dict[str, Any]] = []
with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
    futures = {pool.submit(process_image, image): image for image in images}
    for future in concurrent.futures.as_completed(futures):
        result = future.result()
        results.append(result)
        label = {"pulled": "OK", "skip": "SKIP", "failed": "FAIL"}[result["status"]]
        suffix = f" ({result['reason']})" if result.get("reason") else ""
        display_image = json.dumps(result["image"], ensure_ascii=True)
        print(f"[{label}] {display_image}{suffix}")

order = {image: index for index, image in enumerate(images)}
results.sort(key=lambda item: order[item["image"]])
failed = [item for item in results if item["status"] == "failed"]
report = {
    "total": len(results),
    "pulled": sum(item["status"] == "pulled" for item in results),
    "local": sum(item["status"] == "skip" for item in results),
    "failed": len(failed),
    "digest_pinned": sum(bool(item.get("digest_pinned")) for item in results),
    "results": results,
}
if report_path is not None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Image report: {report_path}")

print(
    f"Done: OK={report['pulled']} SKIP={report['local']} "
    f"FAIL={report['failed']} TOTAL={report['total']}"
)
if failed:
    raise SystemExit(1)
PY

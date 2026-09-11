#!/usr/bin/env python3
"""One-off eval of a solution.patch against input.jsonl task metadata."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness_recorded_common import evaluate_task  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", required=True, help="input.jsonl path")
    parser.add_argument("--instance-id", required=True)
    parser.add_argument("--patch", required=True, help="solution.patch path")
    parser.add_argument("--work-dir", required=True)
    args = parser.parse_args()

    task = None
    for line in Path(args.input).read_text().splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("instance_id") == args.instance_id:
            task = row
            break
    if not task:
        raise SystemExit(f"instance not found: {args.instance_id}")

    patch = Path(args.patch).read_text()
    rec = evaluate_task(task, patch, Path(args.work_dir))
    print(json.dumps(rec, indent=2))
    return 0 if rec.get("resolved") else 1


if __name__ == "__main__":
    raise SystemExit(main())

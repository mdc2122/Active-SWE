#!/usr/bin/env python3
"""Compare a Prime Agent Active-SWE run against Goose/DSH composer baselines."""

from __future__ import annotations

import argparse
import json
from pathlib import Path


BASELINES = {
    "goose-composer-900s": Path(
        "/Users/Morley/Active-SWE/runs/goose-pilot/goose-pilot-acp/20260822_143048/composer-25-regular/recorded.jsonl"
    ),
    "dsh-composer-900s": Path(
        "/Users/Morley/Active-SWE/runs/dsh-pilot/dsh-pilot/20260822_144520/composer-25-regular/recorded.jsonl"
    ),
}


def load_records(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            rows.append(json.loads(line))
    return rows


def summarize(label: str, records: list[dict]) -> dict:
    resolved = sum(1 for r in records if r.get("resolved"))
    tasks = len(records)
    by_instance = {r["instance_id"]: r.get("status") for r in records}
    return {
        "label": label,
        "resolved": resolved,
        "tasks": tasks,
        "resolve_rate": round(resolved / tasks, 3) if tasks else 0.0,
        "by_instance": by_instance,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("prime_run_root", help="Prime pilot run root directory")
    parser.add_argument("--output", default="")
    args = parser.parse_args()

    run_root = Path(args.prime_run_root).resolve()
    prime_path = run_root / "composer-25-regular" / "recorded.jsonl"
    prime_metrics_path = run_root / "composer-25-regular" / "metrics.json"

    rows = [summarize("prime-agent-composer-15m", load_records(prime_path))]
    for label, path in BASELINES.items():
        rows.append(summarize(label, load_records(path)))

    report = {
        "prime_run_root": str(run_root),
        "prime_metrics": json.loads(prime_metrics_path.read_text())
        if prime_metrics_path.is_file()
        else None,
        "comparison": rows,
    }

    text = json.dumps(report, indent=2) + "\n"
    out_path = Path(args.output) if args.output else run_root / "comparison.json"
    out_path.write_text(text, encoding="utf-8")

    print("Active-SWE Composer 2.5 harness comparison (pylint trio, ~15m budget arms)\n")
    print(f"{'Harness':<28} {'Resolved':>10} {'Tasks':>7} {'Rate':>7}")
    print("-" * 56)
    for row in rows:
        print(
            f"{row['label']:<28} {row['resolved']:>10} {row['tasks']:>7} {row['resolve_rate']:>7.1%}"
        )
    print(f"\nWrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

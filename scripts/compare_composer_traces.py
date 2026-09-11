#!/usr/bin/env python3
"""Summarize a composer-compare matrix run for side-by-side trace review."""

from __future__ import annotations

import argparse
import json
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
from harness_recorded_common import slugify  # noqa: E402


def load_recorded(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def task_timing(work_dir: Path, harness: str) -> dict:
    prompt = work_dir / "prompt.txt"
    patch = work_dir / "solution.patch"
    if harness == "goose":
        trace = work_dir / "goose.trace.log"
        activity = work_dir / "goose.log"
    else:
        trace = None
        activity = work_dir / "agent.log"
    out = {}
    for label, path in (
        ("prompt", prompt),
        ("patch", patch),
        ("activity", activity),
        ("trace", trace),
    ):
        if path and path.is_file():
            out[label] = datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
    if patch.is_file():
        out["patch_bytes"] = patch.stat().st_size
    return out


def summarize_arm(run_root: Path, harness: str, model_id: str) -> dict:
    arm_dir = run_root / model_id
    rows = load_recorded(arm_dir / "recorded.jsonl")
    tasks = []
    for row in rows:
        instance_id = row.get("instance_id", "")
        work_dir = arm_dir / "work" / slugify(instance_id)
        tasks.append(
            {
                "instance_id": instance_id,
                "status": row.get("status"),
                "resolved": row.get("resolved"),
                "timing": task_timing(work_dir, harness),
                "work_dir": str(work_dir),
            }
        )
    metrics_path = arm_dir / "metrics.json"
    metrics = json.loads(metrics_path.read_text(encoding="utf-8")) if metrics_path.is_file() else {}
    return {
        "harness": harness,
        "model_id": model_id,
        "run_root": str(arm_dir),
        "metrics": metrics,
        "tasks": tasks,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Compare Goose vs DSH composer traces")
    parser.add_argument("report", help="Path to composer-compare report.json")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable summary")
    args = parser.parse_args()

    report_path = Path(args.report).resolve()
    report = json.loads(report_path.read_text(encoding="utf-8"))
    summaries = []
    for cell in report.get("results", []):
        run_root = Path(cell.get("run_root", ""))
        if not run_root.is_dir():
            continue
        summaries.append(
            summarize_arm(
                run_root,
                cell["harness"],
                cell["model_id"],
            )
        )

    if args.json:
        print(json.dumps(summaries, indent=2))
        return 0

    print(f"Report: {report_path}")
    for arm in summaries:
        metrics = arm.get("metrics") or {}
        print(
            f"\n== {arm['harness']}/{arm['model_id']} "
            f"({metrics.get('resolved', '?')}/{metrics.get('tasks', '?')} resolved, "
            f"{metrics.get('elapsed_seconds', '?')}s) =="
        )
        for task in arm["tasks"]:
            timing = task.get("timing") or {}
            print(
                f"  {task['instance_id']}: {task.get('status')} "
                f"(patch {timing.get('patch', 'n/a')}, {timing.get('patch_bytes', 0)} bytes)"
            )
            print(f"    work: {task['work_dir']}")
            if arm["harness"] == "goose":
                print(f"    trace: {task['work_dir']}/goose.trace.log")
            else:
                print(f"    log: {task['work_dir']}/agent.log")
                sess_root = Path(arm["run_root"]) / ".dsh-home" / "sessions"
                if sess_root.is_dir():
                    print(f"    dsh sessions: {sess_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Re-score a harness pilot run using strict Resolved logic (no re-eval)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCRIPTS_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPTS_ROOT.parent
for path in (PROJECT_ROOT, SCRIPTS_ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from harness_recorded_common import load_jsonl, strict_is_resolved


def rescore_record(run_root: Path) -> dict:
    input_path = run_root / "input.jsonl"
    tasks_by_id = {t["instance_id"]: t for t in load_jsonl(input_path)}
    summary = []

    for model_dir in sorted(p for p in run_root.iterdir() if p.is_dir()):
        recorded_path = model_dir / "recorded.jsonl"
        if not recorded_path.is_file():
            continue

        rows = load_jsonl(recorded_path)
        resolved = 0
        failed = 0
        for row in rows:
            iid = row["instance_id"]
            task = tasks_by_id.get(iid, {})
            gt_f2p = task.get("FAIL_TO_PASS", [])
            gt_p2p = task.get("PASS_TO_PASS", [])

            if not row.get("eval_ok"):
                row["resolved"] = False
                if row.get("status") not in ("resolved",):
                    failed += 1
                continue

            is_resolved = strict_is_resolved(
                gt_f2p,
                gt_p2p,
                row.get("f2p_passed", []),
                row.get("f2p_failed", []),
                row.get("p2p_failed", []),
            )
            row["resolved"] = is_resolved
            row["status"] = "resolved" if is_resolved else "unresolved"
            if is_resolved:
                resolved += 1
            else:
                failed += 1

        recorded_path.write_text("\n".join(json.dumps(r) for r in rows) + "\n")

        metrics_path = model_dir / "metrics.json"
        metrics = json.loads(metrics_path.read_text()) if metrics_path.is_file() else {}
        metrics["tasks"] = len(rows)
        metrics["resolved"] = resolved
        metrics["failed"] = failed
        metrics["resolve_rate"] = resolved / len(rows) if rows else 0.0
        metrics["rescored"] = True
        metrics_path.write_text(json.dumps(metrics, indent=2) + "\n")
        summary.append(metrics)
        print(f"{model_dir.name}: {resolved}/{len(rows)} resolved ({metrics['resolve_rate']:.1%})")

    (run_root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    return {"run_root": str(run_root), "models": summary}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_root", type=Path)
    args = parser.parse_args()
    rescore_record(args.run_root.resolve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

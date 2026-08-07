"""Validate that a Potential JSONL is evaluated and usable as Judge input."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


EVAL_FIELDS = [
    "FAIL_TO_PASS",
    "PASS_TO_PASS",
    "f2p_passed",
    "f2p_failed",
    "p2p_passed",
    "p2p_failed",
    "test_count",
    "f2p_success_count",
]


def iter_jsonl(path: Path):
    with path.open(encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            if line.strip():
                yield lineno, json.loads(line)


def is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path", help="Potential result JSONL.")
    parser.add_argument("--output", default="", help="Optional JSON report path.")
    args = parser.parse_args()

    path = Path(args.path)
    errors = []
    rows = 0
    success_rows = 0
    evaluated_rows = 0
    test_patch_rows = 0
    f2p_rows = 0

    for lineno, row in iter_jsonl(path):
        rows += 1
        status = str(row.get("status", ""))
        if row.get("test_patch"):
            test_patch_rows += 1
        if status == "success":
            success_rows += 1

        missing = [field for field in EVAL_FIELDS if field not in row]
        if missing:
            errors.append({
                "line": lineno,
                "instance_id": row.get("instance_id", ""),
                "status": status,
                "missing_eval_fields": missing,
            })
            continue

        bad_lists = [
            field for field in ("FAIL_TO_PASS", "PASS_TO_PASS", "f2p_passed", "f2p_failed", "p2p_passed", "p2p_failed")
            if not isinstance(row.get(field), list)
        ]
        if bad_lists:
            errors.append({
                "line": lineno,
                "instance_id": row.get("instance_id", ""),
                "status": status,
                "bad_list_fields": bad_lists,
            })

        if not is_number(row.get("test_count")) or not is_number(row.get("f2p_success_count")):
            errors.append({
                "line": lineno,
                "instance_id": row.get("instance_id", ""),
                "status": status,
                "bad_numeric_fields": {
                    "test_count": row.get("test_count"),
                    "f2p_success_count": row.get("f2p_success_count"),
                },
            })
            continue

        evaluated_rows += 1
        if row.get("f2p_success_count", 0) > 0:
            f2p_rows += 1

    if rows == 0:
        errors.append({"error": "empty_potential_result"})

    report = {
        "path": str(path),
        "ok": not errors,
        "rows": rows,
        "success_rows": success_rows,
        "evaluated_rows": evaluated_rows,
        "test_patch_rows": test_patch_rows,
        "f2p_rows": f2p_rows,
        "errors": errors[:20],
        "error_count": len(errors),
    }

    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

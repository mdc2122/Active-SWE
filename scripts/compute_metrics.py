"""Compute the six Active-SWE paper metrics.

The denominator is always the number of input instances for the evaluated run.
Missing or failed stage rows contribute zero; they are not removed from N.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
from pathlib import Path
from typing import Any


METRIC_COLUMNS = ("LR", "LP", "Resolved", "Count", "TV", "Revealed")


def iter_jsonl(path: Path):
    with path.open(encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            if line.strip():
                yield lineno, json.loads(line)


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def as_number(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return default
    return default


def as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y"}
    return False


def row_key(row: dict[str, Any]) -> tuple[str, str]:
    return str(row.get("set", "") or ""), str(row.get("instance_id", "") or "")


def load_rows(path: Path) -> list[dict[str, Any]]:
    return [row for _lineno, row in iter_jsonl(path)]


def index_result(path: Path | None, input_rows: list[dict[str, Any]]) -> tuple[dict[Any, dict[str, Any]], dict[str, Any]]:
    if path is None:
        return {}, {"path": None, "rows": 0, "duplicate_keys": [], "ambiguous_legacy_ids": []}

    rows = load_rows(path)
    input_iid_counts = Counter(str(row.get("instance_id", "") or "") for row in input_rows)
    result: dict[Any, dict[str, Any]] = {}
    key_counts: Counter[Any] = Counter()
    ambiguous_legacy_ids: set[str] = set()

    for row in rows:
        key = row_key(row)
        if key[1]:
            result[key] = row
            key_counts[key] += 1

        legacy_id = str(row.get("instance_id", "") or "")
        if legacy_id and input_iid_counts[legacy_id] == 1:
            result.setdefault(legacy_id, row)
        elif legacy_id:
            ambiguous_legacy_ids.add(legacy_id)

    duplicate_keys = [
        {"set": key[0], "instance_id": key[1], "count": count}
        for key, count in key_counts.items()
        if count > 1
    ]
    return result, {
        "path": str(path),
        "rows": len(rows),
        "duplicate_keys": duplicate_keys[:20],
        "ambiguous_legacy_ids": sorted(ambiguous_legacy_ids)[:20],
    }


def lookup(index: dict[Any, dict[str, Any]], row: dict[str, Any], iid_counts: Counter[str]) -> dict[str, Any] | None:
    key = row_key(row)
    if key in index:
        return index[key]
    iid = key[1]
    if iid and iid_counts[iid] == 1:
        return index.get(iid)
    return None


def get_potential_counts(row: dict[str, Any] | None) -> tuple[int, int]:
    if not row:
        return 0, 0

    if "test_count" in row:
        test_count = int(as_number(row.get("test_count"), 0))
    else:
        test_count = len(as_list(row.get("FAIL_TO_PASS"))) + len(as_list(row.get("PASS_TO_PASS")))

    if "f2p_success_count" in row:
        f2p_success_count = int(as_number(row.get("f2p_success_count"), 0))
    else:
        f2p_success_count = len(as_list(row.get("f2p_passed")))

    return max(test_count, 0), max(f2p_success_count, 0)


def revealed_ok(row: dict[str, Any] | None, tv: int) -> bool:
    """Paper definition: valid revelation requires TV=1 and full bug coverage."""
    if not row:
        return False
    eval_error = row.get("eval_error")
    has_eval_error = bool(eval_error) and str(eval_error).lower() not in {"none", "null", ""}
    return bool(tv) and as_bool(row.get("all_effective_bugs_validated_by_f2p")) and not has_eval_error


def empty_acc() -> dict[str, float]:
    return {
        "N": 0,
        "lr_sum": 0.0,
        "lp_sum": 0.0,
        "resolved_sum": 0.0,
        "count_sum": 0.0,
        "tv_sum": 0.0,
        "revealed_sum": 0.0,
        "recorded_missing": 0,
        "potential_missing": 0,
        "judge_missing": 0,
    }


def finalize(acc: dict[str, float]) -> dict[str, Any]:
    n = int(acc["N"])
    if n <= 0:
        return {"N": 0, **{name: 0.0 for name in METRIC_COLUMNS}}
    return {
        "N": n,
        "LR": acc["lr_sum"] / n * 100.0,
        "LP": acc["lp_sum"] / n * 100.0,
        "Resolved": acc["resolved_sum"] / n * 100.0,
        "Count": acc["count_sum"] / n,
        "TV": acc["tv_sum"] / n * 100.0,
        "Revealed": acc["revealed_sum"] / n * 100.0,
    }


def compute(input_path: Path, recorded_path: Path | None, potential_path: Path | None, judge_path: Path | None) -> dict[str, Any]:
    input_rows = load_rows(input_path)
    iid_counts = Counter(str(row.get("instance_id", "") or "") for row in input_rows)
    recorded_index, recorded_info = index_result(recorded_path, input_rows)
    potential_index, potential_info = index_result(potential_path, input_rows)
    judge_index, judge_info = index_result(judge_path, input_rows)

    # The public report is one aggregate for the exact rows supplied to this
    # run. ``set`` remains part of the record key to disambiguate duplicate
    # instance IDs, but does not create simple/hard result sections or files.
    acc = empty_acc()
    for input_row in input_rows:
        recorded = lookup(recorded_index, input_row, iid_counts)
        potential = lookup(potential_index, input_row, iid_counts)
        judge = lookup(judge_index, input_row, iid_counts)
        test_count, f2p_success_count = get_potential_counts(potential)
        # An empty test set cannot demonstrate a revealed bug. The equality
        # enforces F2P for every generated test; the non-empty guard prevents
        # the vacuous empty-set case from receiving TV=1.
        tv = int(test_count > 0 and f2p_success_count == test_count)

        acc["N"] += 1
        if recorded:
            acc["lr_sum"] += as_number(recorded.get("hunk_recall"), 0.0)
            acc["lp_sum"] += as_number(recorded.get("hunk_precision"), 0.0)
            acc["resolved_sum"] += 1.0 if as_bool(recorded.get("strict_resolved")) else 0.0
        else:
            acc["recorded_missing"] += 1

        if potential:
            acc["count_sum"] += test_count
            acc["tv_sum"] += tv
        else:
            acc["potential_missing"] += 1

        if judge:
            acc["revealed_sum"] += 1.0 if revealed_ok(judge, tv) else 0.0
        else:
            acc["judge_missing"] += 1

    metric_values = finalize(acc)
    missing_values = {
        "recorded": int(acc["recorded_missing"]),
        "potential": int(acc["potential_missing"]),
        "judge": int(acc["judge_missing"]),
    }
    return {
        "input": str(input_path),
        "metrics": metric_values,
        "audit": {
            "stage_results": {"recorded": recorded_info, "potential": potential_info, "judge": judge_info},
            "missing": missing_values,
        },
    }


def format_table(metrics: dict[str, Any]) -> str:
    headers = ("N", *METRIC_COLUMNS)
    row = (
        str(metrics["N"]),
        f"{metrics['LR']:.2f}",
        f"{metrics['LP']:.2f}",
        f"{metrics['Resolved']:.2f}",
        f"{metrics['Count']:.2f}",
        f"{metrics['TV']:.2f}",
        f"{metrics['Revealed']:.2f}",
    )
    widths = [max(len(str(headers[i])), len(row[i])) for i in range(len(headers))]
    out = ["  ".join(str(headers[i]).ljust(widths[i]) for i in range(len(headers)))]
    out.append("  ".join("-" * w for w in widths))
    out.append("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))))
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="Input benchmark JSONL for this run; its row count is N.")
    parser.add_argument("--recorded", default="", help="Recorded result JSONL.")
    parser.add_argument("--potential", default="", help="Potential result JSONL.")
    parser.add_argument("--judge", default="", help="Judge result JSONL.")
    parser.add_argument("--output", default="", help="Optional JSON report path.")
    parser.add_argument("--table", action="store_true", help="Print a compact table.")
    args = parser.parse_args()

    def optional_path(value: str) -> Path | None:
        return Path(value) if value else None

    report = compute(
        Path(args.input),
        optional_path(args.recorded),
        optional_path(args.potential),
        optional_path(args.judge),
    )
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.table:
        print(format_table(report["metrics"]))
    else:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

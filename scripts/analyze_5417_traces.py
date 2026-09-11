#!/usr/bin/env python3
"""Forensic summary for pylint-5417 agent traces (Goose ACP vs goose run, etc.)."""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

VARIADIC_MARKERS = (
    "_no_context_variadic_positional",
    "_no_context_variadic",
    "starargs",
    "variadic",
    "regression_no_value_for_parameter",
)
RABBIT_HOLE_MARKERS = (
    "astroid",
    "find /",
    "unittest_typecheck",
    "test_functional",
    "conda",
    "site-packages",
    "python3.13",
    "battery",
)
EDIT_MARKERS = (
    "▸ edit",
    "StrReplace",
    "apply_variadic",
    "restore_variadic",
    "git --no-pager diff",
    "git diff",
)
GOLD_SNIPPET = "variadics = node.starargs + node.kwargs"


def read_text(path: Path) -> str:
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def pick_activity_files(work_dir: Path) -> tuple[Path | None, Path | None]:
    trace = work_dir / "goose.trace.log"
    goose = work_dir / "goose.log"
    agent = work_dir / "agent.log"
    if trace.is_file():
        return trace, goose if goose.is_file() else trace
    if goose.is_file() and goose.read_text(encoding="utf-8", errors="replace")[:200].startswith("# /"):
        return None, goose
    if agent.is_file():
        return None, agent
    if goose.is_file():
        return None, goose
    return None, None


def count_markers(text: str, markers: tuple[str, ...]) -> dict[str, int]:
    lower = text.lower()
    return {m: lower.count(m.lower()) for m in markers}


def count_shell_steps(text: str) -> int:
    return len(re.findall(r"▸ shell", text))


def count_edit_steps(text: str) -> int:
    edits = len(re.findall(r"▸ edit", text))
    if edits:
        return edits
    return sum(1 for m in EDIT_MARKERS if m in text and m not in ("git --no-pager diff", "git diff"))


def first_marker_line(text: str, markers: tuple[str, ...]) -> str | None:
    for i, line in enumerate(text.splitlines(), 1):
        low = line.lower()
        for m in markers:
            if m.lower() in low:
                return f"L{i}: {line.strip()[:120]}"
    return None


def parse_trace_duration_seconds(trace_text: str) -> int | None:
    stamps = re.findall(r"\[(\d{2}:\d{2}:\d{2})\]", trace_text)
    if len(stamps) < 2:
        return None
    try:
        start = datetime.strptime(stamps[0], "%H:%M:%S")
        end = datetime.strptime(stamps[-1], "%H:%M:%S")
        delta = (end - start).seconds
        if delta < 0:
            delta += 24 * 3600
        return delta
    except ValueError:
        return None


def patch_analysis(patch_path: Path) -> dict:
    text = read_text(patch_path)
    if not text.strip():
        return {"has_patch": False, "gold_overlap": False, "bytes": 0}
    gold = GOLD_SNIPPET in text
    variadic_hunk = "_no_context_variadic_positional" in text
    return {
        "has_patch": True,
        "bytes": len(text),
        "gold_overlap": gold,
        "touches_variadic_helper": variadic_hunk,
        "lines": text.count("\n") + 1,
    }


@dataclass
class TraceReport:
    label: str
    work_dir: str
    status: str = "unknown"
    resolved: bool | None = None
    duration_seconds: int | None = None
    shell_steps: int = 0
    edit_signals: int = 0
    variadic_hits: dict[str, int] = field(default_factory=dict)
    rabbit_hole_hits: dict[str, int] = field(default_factory=dict)
    first_variadic: str | None = None
    patch: dict = field(default_factory=dict)
    on_correct_path: str = "unknown"
    notes: list[str] = field(default_factory=list)


def classify_path(report: TraceReport) -> str:
    v_total = sum(report.variadic_hits.values())
    r_total = sum(report.rabbit_hole_hits.values())
    p = report.patch

    if p.get("gold_overlap"):
        return "yes — gold patch"
    if p.get("touches_variadic_helper") and not p.get("gold_overlap"):
        return "partial — variadic edit but not gold"
    if report.edit_signals > 0 and v_total > 0:
        return "likely — edited after finding variadic code"
    if v_total > 0 and report.edit_signals == 0 and r_total > v_total:
        return "no — read variadic then rabbit-holed"
    if v_total > 0 and report.edit_signals == 0:
        return "weak — found variadic code, no edit"
    if r_total > 5 and v_total == 0:
        return "no — exploration without localization"
    if not p.get("has_patch") and report.duration_seconds and report.duration_seconds >= 850:
        return "no — timed out without patch"
    return "unclear"


def analyze_work_dir(label: str, work_dir: Path, recorded: dict | None = None) -> TraceReport:
    trace_path, activity_path = pick_activity_files(work_dir)
    trace_text = read_text(trace_path) if trace_path else ""
    activity_text = read_text(activity_path) if activity_path else ""
    combined = f"{trace_text}\n{activity_text}"

    report = TraceReport(label=label, work_dir=str(work_dir))
    if recorded:
        report.status = str(recorded.get("status", "unknown"))
        report.resolved = recorded.get("resolved")

    report.duration_seconds = parse_trace_duration_seconds(trace_text)
    if report.duration_seconds is None and activity_path and activity_path.is_file():
        prompt = work_dir / "prompt.txt"
        if prompt.is_file():
            report.duration_seconds = max(
                0, int(activity_path.stat().st_mtime - prompt.stat().st_mtime)
            )

    report.shell_steps = count_shell_steps(combined)
    report.edit_signals = count_edit_steps(combined)
    report.variadic_hits = count_markers(combined, VARIADIC_MARKERS)
    report.rabbit_hole_hits = count_markers(combined, RABBIT_HOLE_MARKERS)
    report.first_variadic = first_marker_line(combined, VARIADIC_MARKERS)
    report.patch = patch_analysis(work_dir / "solution.patch")
    report.on_correct_path = classify_path(report)

    if trace_path is None and "goose acp trace" in activity_text[:500]:
        report.notes.append("ACP jsonl log only — tool calls may be hidden inside provider")
    if "[TIMEOUT]" in combined:
        report.notes.append("timeout")
    return report


def load_recorded_status(arm_dir: Path, instance_id: str) -> dict | None:
    path = arm_dir / "recorded.jsonl"
    if not path.is_file():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if row.get("instance_id") == instance_id:
            return row
    return None


def print_report(report: TraceReport) -> None:
    print(f"\n## {report.label}")
    print(f"   dir: {report.work_dir}")
    print(f"   status: {report.status}  resolved: {report.resolved}")
    dur = f"{report.duration_seconds}s" if report.duration_seconds is not None else "?"
    print(f"   duration: {dur}  shell_steps: {report.shell_steps}  edit_signals: {report.edit_signals}")
    print(f"   variadic hits: {sum(report.variadic_hits.values())}  rabbit-hole hits: {sum(report.rabbit_hole_hits.values())}")
    if report.first_variadic:
        print(f"   first variadic: {report.first_variadic}")
    p = report.patch
    if p.get("has_patch"):
        print(
            f"   patch: {p.get('bytes')} bytes, gold={p.get('gold_overlap')}, "
            f"variadic_hunk={p.get('touches_variadic_helper')}"
        )
    else:
        print("   patch: none")
    print(f"   correct path? {report.on_correct_path}")
    if report.notes:
        print(f"   notes: {', '.join(report.notes)}")


DEFAULT_ARMS = [
    (
        "composer / goose-acp (win)",
        "runs/goose-pilot/goose-pilot-acp/20260822_161924/composer-25-regular",
    ),
    (
        "deepseek / goose-acp (win)",
        "runs/goose-pilot/goose-pilot-acp/20260822_113353/deepseek-v4-flash-high",
    ),
    (
        "deepseek / goose-run (lose)",
        "runs/goose-pilot/goose-pilot/20260821_222059/deepseek-v4-flash-high",
    ),
    (
        "glm / goose-run (lose)",
        "runs/goose-pilot/goose-pilot-glm-smoke/20260822_180413/glm-5.3-high",
    ),
    (
        "grok / goose-run (lose)",
        "runs/goose-pilot/goose-pilot-grok46-smoke/20260824_085743/grok-4.6-high",
    ),
]

INSTANCE = "pylint-dev__pylint-5417"


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze pylint-5417 agent traces")
    parser.add_argument(
        "--arm",
        action="append",
        default=[],
        metavar="LABEL=ARM_DIR",
        help="Add arm (arm dir contains work/pylint-dev__pylint-5417)",
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    project = Path(__file__).resolve().parents[1]
    arms: list[tuple[str, Path]] = []
    for label, rel in DEFAULT_ARMS:
        arms.append((label, project / rel))
    for spec in args.arm:
        label, _, path = spec.partition("=")
        arms.append((label or path, Path(path).resolve()))

    reports: list[TraceReport] = []
    for label, arm_dir in arms:
        work_dir = arm_dir / "work" / INSTANCE
        if not work_dir.is_dir():
            continue
        recorded = load_recorded_status(arm_dir, INSTANCE)
        reports.append(analyze_work_dir(label, work_dir, recorded))

    if args.json:
        print(json.dumps([asdict(r) for r in reports], indent=2))
        return 0

    print("pylint-5417 trace forensics")
    print("=" * 60)
    for report in reports:
        print_report(report)

    print("\n## Summary table")
    print(f"{'arm':<32} {'resolved':<9} {'dur':<6} {'shell':<6} {'edit':<5} {'path'}")
    for r in reports:
        dur = str(r.duration_seconds or "?")
        res = str(r.resolved) if r.resolved is not None else "?"
        print(
            f"{r.label:<32} {res:<9} {dur:<6} {r.shell_steps:<6} {r.edit_signals:<5} {r.on_correct_path}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

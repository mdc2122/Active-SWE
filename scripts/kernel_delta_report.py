#!/usr/bin/env python3
"""Quantify what the Prime kernel bridge added in an Active-SWE bridge-ON run.

Reads each task's prime.log (the --mode json event stream Prime Agent emits —
the same events Prime Trace normalizes) and reports:
  - wall time, assistant turns, kernel cells (by origin: intercept/pre/post)
  - kernel busy time, error cells, longest cells
  - Cursor tool mirror counts (what Cursor did itself)
  - routed command categories (what the kernel actually executed)
Compares against the Aug-24 no-bridge baseline timings.

Usage: python3 kernel_delta_report.py <run_root_dir> [--baseline 281,268,299]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

ID_RE = re.compile(r"prime-kernel-(intercept|pre|post)-")


def categorize(cmd: str) -> str:
    c = cmd.strip().split("\n")[0][:120]
    low = c.lower()
    if "docker exec" in low or "docker " in low:
        return "docker"
    if low.startswith(("grep", "rg ", "find", "ls", "cat", "head", "tail", "sed", "wc")):
        return "inspect"
    if low.startswith(("git ",)) or " git " in low:
        return "git"
    if low.startswith(("python", "pytest", "pip", "uv ")):
        return "python/test"
    if low.startswith(("cd ", "export", "echo", "mkdir", "touch", "cp ", "mv ", "rm ", "diff", "patch", "apply")):
        return "file/shell"
    if re.match(r"^[A-Za-z0-9_./-]+=", low):
        return "file/shell"
    return "other"


def analyze_task(log: Path) -> dict | None:
    cells, assistant_turns, user_turns = [], 0, 0
    mirror_tool = mirror_done = 0
    kernel_errors = 0
    ts_first = ts_last = None
    intercept_notice = kernel_notice = 0
    routed_cmds: Counter[str] = Counter()
    for line in log.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        t = ev.get("type")
        ts = ev.get("timestamp") or (ev.get("message") or {}).get("timestamp")
        if isinstance(ts, (int, float)):
            ts_first = ts if ts_first is None else min(ts_first, ts)
            ts_last = ts if ts_last is None else max(ts_last, ts)
        if t == "message_end":
            msg = ev.get("message") or {}
            if msg.get("role") == "assistant":
                assistant_turns += 1
                for blk in msg.get("content") or []:
                    if isinstance(blk, dict) and blk.get("type") == "text":
                        tx = blk.get("text", "")
                        mirror_tool += tx.count("[Cursor tool (")
                        mirror_done += tx.count("Cursor tool completed")
                        intercept_notice += tx.count("prime-kernel intercept")
                        kernel_notice += tx.count("executing on Prime IPython")
            elif msg.get("role") == "user":
                user_turns += 1
        elif t == "tool_execution_start":
            if ev.get("toolName") == "ipython":
                code = (ev.get("args") or {}).get("code", "")
                if code.startswith("%%bash"):
                    routed_cmds[categorize(code[6:])] += 1
                elif code.strip():
                    routed_cmds["python-cell"] += 1
        elif t == "tool_execution_end":
            if ev.get("toolName") != "ipython":
                continue
            tid = ev.get("toolCallId", "")
            m = ID_RE.search(tid)
            origin = m.group(1) if m else "native"
            det = ((ev.get("result") or {}).get("details")) or {}
            dur = det.get("durationMs") or 0
            out = ((ev.get("result") or {}).get("content") or [{}])
            text = out[0].get("text", "") if out else ""
            is_err = bool(ev.get("isError"))
            kernel_errors += int(is_err)
            arg_code = ""
            # find matching toolCall args from message stream is costly; approximate
            # command category from the toolCall text if present in same line
            cells.append(
                {"id": tid, "origin": origin, "ms": dur, "err": is_err, "out_len": len(text)}
            )
    if not cells and assistant_turns == 0:
        return None
    origins = Counter(c["origin"] for c in cells)
    busy_ms = sum(c["ms"] for c in cells)
    longest = sorted(cells, key=lambda c: -c["ms"])[:3]
    wall_s = round((ts_last - ts_first) / 1000, 1) if ts_first and ts_last else 0
    return {
        "wall_s": wall_s,
        "assistant_turns": assistant_turns,
        "user_turns": user_turns,
        "kernel_cells": len(cells),
        "cells_by_origin": dict(origins),
        "kernel_busy_s": round(busy_ms / 1000, 1),
        "kernel_share_pct": round(100 * busy_ms / 1000 / wall_s, 1) if wall_s else 0,
        "kernel_error_cells": kernel_errors,
        "longest_cells_ms": [c["ms"] for c in longest],
        "cursor_tool_mirrors": mirror_tool,
        "cursor_tool_completions": mirror_done,
        "intercept_notices": intercept_notice,
        "routed_cmd_categories": dict(routed_cmds.most_common()),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_root")
    ap.add_argument("--baseline", default="281,268,299")
    args = ap.parse_args()

    root = Path(args.run_root)
    arm_dirs = [d for d in root.iterdir() if d.is_dir()] if root.exists() else []
    work_root = None
    for arm in arm_dirs:
        w = arm / "work"
        if w.is_dir():
            work_root = w
            break
    if work_root is None:
        print(f"no work/ dir under {root}", file=sys.stderr)
        return 1

    baseline = dict(zip(
        ["5417", "4010", "6577"],
        [float(x) for x in args.baseline.split(",")],
    ))

    print(f"{'task':<28}{'wall':>7}{'base':>7}{'Δ':>7}{'turns':>7}"
          f"{'cells':>7}{'icept':>7}{'busy':>7}{'err':>5}")
    print("-" * 84)
    total = {"wall": 0.0, "base": 0.0, "cells": 0, "icept": 0, "busy": 0.0, "err": 0}
    per_task_detail = {}
    for task_dir in sorted(work_root.iterdir()):
        log = task_dir / "prime.log"
        if not log.exists():
            continue
        stats = analyze_task(log)
        if stats is None:
            continue
        key = next((k for k in baseline if k in task_dir.name), None)
        base = baseline.get(key)
        icept = stats["cells_by_origin"].get("intercept", 0)
        short = task_dir.name.replace("pylint-dev__pylint", "pylint").replace("pylint__", "pylint-")
        print(f"{short:<28}{stats['wall_s']:>7}{base or '—':>7}"
              f"{(round(stats['wall_s'] - base, 1) if base else '—'):>7}"
              f"{stats['assistant_turns']:>7}{stats['kernel_cells']:>7}{icept:>7}"
              f"{stats['kernel_busy_s']:>7}{stats['kernel_error_cells']:>5}")
        total["wall"] += stats["wall_s"]
        total["base"] += base or 0
        total["cells"] += stats["kernel_cells"]
        total["icept"] += icept
        total["busy"] += stats["kernel_busy_s"]
        total["err"] += stats["kernel_error_cells"]
        per_task_detail[short] = stats

    print("-" * 84)
    print(f"{'TOTAL':<28}{total['wall']:>7}{total['base']:>7}"
          f"{round(total['wall'] - total['base'], 1):>7}{'':>7}"
          f"{total['cells']:>7}{total['icept']:>7}{total['busy']:>7}{total['err']:>5}")
    print()
    for name, s in per_task_detail.items():
        print(f"## {name}")
        for k in ("cells_by_origin", "routed_cmd_categories", "kernel_share_pct",
                  "cursor_tool_mirrors", "cursor_tool_completions", "longest_cells_ms"):
            print(f"   {k}: {s[k]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

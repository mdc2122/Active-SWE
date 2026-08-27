#!/usr/bin/env python3
"""Summarize Prime Agent Active-SWE run: ipython/bash mix, success rate, speed."""
from __future__ import annotations

import argparse
import json
import re
from collections import Counter
from pathlib import Path

ID_RE = re.compile(r"prime-kernel-(intercept|pre|post|fulfill)-")


def analyze_fulfill_log(path: Path) -> dict:
    if not path.is_file():
        return {"fulfill_calls": 0, "fulfill_ok": 0, "fulfill_err": 0, "fulfill_success_pct": 0.0}
    ok = err = 0
    for line in path.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if rec.get("exitCode", 1) == 0:
            ok += 1
        else:
            err += 1
    total = ok + err
    return {
        "fulfill_calls": total,
        "fulfill_ok": ok,
        "fulfill_err": err,
        "fulfill_success_pct": round(100 * ok / total, 1) if total else 0.0,
    }


def analyze_prime_log(log: Path) -> dict:
    ipy_calls = 0
    bash_cells = 0
    py_cells = 0
    ipy_ok = 0
    ipy_err = 0
    assistant_turns = 0
    ts_first = ts_last = None
    routed = Counter()
    pending: dict[str, bool] = {}

    for line in log.read_text(errors="replace").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        ts = ev.get("timestamp") or (ev.get("message") or {}).get("timestamp")
        if isinstance(ts, (int, float)):
            ts_first = ts if ts_first is None else min(ts_first, ts)
            ts_last = ts if ts_last is None else max(ts_last, ts)
        t = ev.get("type")
        if t == "message_end":
            msg = ev.get("message") or {}
            if msg.get("role") == "assistant":
                assistant_turns += 1
        elif t == "tool_execution_start" and ev.get("toolName") == "ipython":
            cid = ev.get("toolCallId", "")
            code = (ev.get("args") or {}).get("code", "")
            ipy_calls += 1
            if code.strip().startswith("%%bash") or re.match(r"^%%bash", code, re.M):
                bash_cells += 1
                routed["bash"] += 1
            else:
                py_cells += 1
                routed["python"] += 1
            pending[cid] = True
        elif t == "tool_execution_end" and ev.get("toolName") == "ipython":
            cid = ev.get("toolCallId", "")
            if not pending.get(cid):
                continue
            pending[cid] = False
            is_err = bool(ev.get("isError"))
            out = ((ev.get("result") or {}).get("content") or [{}])
            text = out[0].get("text", "") if out else ""
            if is_err or re.search(
                r"traceback|syntaxerror|nameerror|error:|exception|aborted",
                text,
                re.I,
            ):
                ipy_err += 1
            else:
                ipy_ok += 1

    wall_s = round((ts_last - ts_first) / 1000, 1) if ts_first and ts_last else 0
    total_ipy_results = ipy_ok + ipy_err
    return {
        "wall_s": wall_s,
        "assistant_turns": assistant_turns,
        "ipython_calls": ipy_calls,
        "bash_cells": bash_cells,
        "python_cells": py_cells,
        "bash_pct": round(100 * bash_cells / ipy_calls, 1) if ipy_calls else 0,
        "ipython_ok": ipy_ok,
        "ipython_err": ipy_err,
        "ipython_success_pct": round(100 * ipy_ok / total_ipy_results, 1) if total_ipy_results else 0,
        "routed": dict(routed),
    }


def analyze_arm(arm_dir: Path) -> dict:
    metrics_path = arm_dir / "metrics.json"
    metrics = json.loads(metrics_path.read_text()) if metrics_path.is_file() else {}
    work = arm_dir / "work"
    tasks = []
    if work.is_dir():
        for td in sorted(work.iterdir()):
            log = td / "prime.log"
            if log.is_file():
                st = analyze_prime_log(log)
                st.update(analyze_fulfill_log(td / ".prime-kernel-fulfill.jsonl"))
                st["instance_id"] = td.name
                tasks.append(st)
    agg = {
        "wall_s": sum(t["wall_s"] for t in tasks),
        "ipython_calls": sum(t["ipython_calls"] for t in tasks),
        "bash_cells": sum(t["bash_cells"] for t in tasks),
        "python_cells": sum(t["python_cells"] for t in tasks),
        "ipython_ok": sum(t["ipython_ok"] for t in tasks),
        "ipython_err": sum(t["ipython_err"] for t in tasks),
        "fulfill_calls": sum(t.get("fulfill_calls", 0) for t in tasks),
        "fulfill_ok": sum(t.get("fulfill_ok", 0) for t in tasks),
        "fulfill_err": sum(t.get("fulfill_err", 0) for t in tasks),
    }
    tot = agg["ipython_ok"] + agg["ipython_err"]
    fulfill_tot = agg["fulfill_ok"] + agg["fulfill_err"]
    agg["bash_pct"] = round(100 * agg["bash_cells"] / agg["ipython_calls"], 1) if agg["ipython_calls"] else 0
    agg["ipython_success_pct"] = round(100 * agg["ipython_ok"] / tot, 1) if tot else 0
    agg["fulfill_success_pct"] = round(100 * agg["fulfill_ok"] / fulfill_tot, 1) if fulfill_tot else 0
    return {"metrics": metrics, "tasks": tasks, "aggregate": agg}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("run_root", type=Path)
    ap.add_argument("--json-out", type=Path, default=None)
    args = ap.parse_args()
    root = args.run_root
    report = {"run_root": str(root), "arms": {}}
    for arm in sorted(root.iterdir()):
        if not arm.is_dir() or arm.name == "input.jsonl":
            continue
        report["arms"][arm.name] = analyze_arm(arm)

    print(f"Run: {root}")
    print(f"{'model':<20} {'resolved':>8} {'wall':>7} {'ipy':>5} {'bash%':>6} {'ok':>5} {'err':>5} {'succ%':>6} {'fulfill':>7}")
    print("-" * 82)
    for name, data in report["arms"].items():
        m = data["metrics"]
        a = data["aggregate"]
        res = f"{m.get('resolved',0)}/{m.get('tasks',0)}"
        fulfill = a.get("fulfill_calls", 0)
        print(
            f"{name:<20} {res:>8} {a['wall_s']:>7.0f} {a['ipython_calls']:>5} "
            f"{a['bash_pct']:>6.1f} {a['ipython_ok']:>5} {a['ipython_err']:>5} {a['ipython_success_pct']:>6.1f} "
            f"{fulfill:>7}"
        )
    if args.json_out:
        args.json_out.write_text(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

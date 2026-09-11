#!/usr/bin/env python3
"""Morley 1h matrix: Goose ACP vs DSH across three models.

Phases:
  smoke            — one task (pylint-5417) per harness×model cell; validates artifacts
  full             — 3600s/model budget, full 10-task input (sequential arms)
  composer-compare — staggered Goose ACP vs full DSH cursor-acp on the same pylint trio
                     (no cursor-agent contention; Goose arm then DSH arm)

Usage:
  python scripts/run_morley_1h_matrix.py smoke
  python scripts/run_morley_1h_matrix.py full
  python scripts/run_morley_1h_matrix.py composer-compare
  python scripts/run_morley_1h_matrix.py smoke --only-cell goose:composer-25-regular
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_ROOT = PROJECT_ROOT / "scripts"
if str(SCRIPTS_ROOT) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_ROOT))
from harness_recorded_common import slugify  # noqa: E402
SMOKE_INSTANCE = "pylint-dev__pylint-5417"
GOOSE_CONFIG = PROJECT_ROOT / "config/goose-pilot-acp.json"
DSH_CONFIG = PROJECT_ROOT / "config/dsh-pilot.json"

MODEL_IDS = [
    "deepseek-v4-flash-high",
    "gpt-5.6-luna-max",
    "composer-25-regular",
]

# Goose ACP + DSH cursor-acp both drive cursor-agent — always stagger Composer.
COMPOSER_MODEL_ID = "composer-25-regular"

# pylint trio used for apples-to-apples Composer harness comparison.
COMPOSER_COMPARE_INSTANCES = [
    "pylint-dev__pylint-5417",
    "pylint-dev__pylint__4010",
    "pylint-dev__pylint-6577",
]

COMPOSER_COMPARE_CELLS = [
    ("goose", COMPOSER_MODEL_ID),
    ("dsh", COMPOSER_MODEL_ID),
]

SMOKE_CELLS = [(h, m) for h in ("goose", "dsh") for m in MODEL_IDS]


def git_head() -> str:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=True,
        )
        return out.stdout.strip()
    except Exception:
        return "unknown"


def cleanup_stale_agents() -> None:
    """Kill long-running cursor-agent benchmark zombies (not desktop ACP servers)."""
    try:
        out = subprocess.run(["ps", "aux"], capture_output=True, text=True, check=True)
    except Exception:
        return
    for line in out.stdout.splitlines():
        if "cursor-agent" not in line or "grep" in line:
            continue
        if " acp" in line and "Execution Environment" not in line:
            continue
        if "Execution Environment" not in line and "pylint" not in line and "django" not in line:
            continue
        parts = line.split()
        if len(parts) < 2:
            continue
        pid = parts[1]
        try:
            subprocess.run(["kill", pid], capture_output=True, timeout=5)
        except Exception:
            pass


def cleanup_containers() -> None:
    for prefix in ("goose-aswe-", "dsh-aswe-"):
        out = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"name={prefix}"],
            capture_output=True,
            text=True,
        )
        ids = [x for x in (out.stdout or "").split() if x]
        if ids:
            subprocess.run(["docker", "rm", "-f", *ids], capture_output=True)


def run_pilot(
    harness: str,
    model_id: str,
    *,
    phase: str,
    smoke: bool,
    instances: list[str] | None = None,
    budget_seconds: int | None = None,
) -> tuple[int, str, str]:
    script = "goose_recorded_pilot.py" if harness == "goose" else "dsh_recorded_pilot.py"
    config = GOOSE_CONFIG if harness == "goose" else DSH_CONFIG
    cmd = [
        sys.executable,
        str(PROJECT_ROOT / "scripts" / script),
        "--config",
        str(config.relative_to(PROJECT_ROOT)),
        "--only-model",
        model_id,
    ]
    if instances:
        for instance_id in instances:
            cmd.extend(["--only-instance", instance_id])
    if smoke:
        cmd.extend(["--only-instance", SMOKE_INSTANCE])
        budget = budget_seconds or (1800 if harness == "dsh" else 900)
        cmd.extend(["--model-budget-seconds", str(budget)])
        cmd.extend(["--timeout-seconds", str(budget)])
    else:
        budget = budget_seconds or 3600
        cmd.extend(["--model-budget-seconds", str(budget)])
        cmd.extend(["--timeout-seconds", str(budget)])

    log_name = f"{phase}-{harness}-{model_id}.log"
    log_dir = PROJECT_ROOT / "runs" / "morley-1h-matrix" / phase / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / log_name

    print(f"\n>>> {' '.join(cmd)}", flush=True)
    proc = subprocess.run(
        cmd,
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
    )
    combined = (proc.stdout or "") + (proc.stderr or "")
    log_path.write_text(combined, encoding="utf-8")

    run_root = ""
    match = re.search(r"Done\. Run root: (.+)", combined)
    if match:
        run_root = match.group(1).strip()
    return proc.returncode, run_root, str(log_path)


def run_cell(
    harness: str,
    model_id: str,
    *,
    phase: str,
    smoke: bool,
    instances: list[str] | None = None,
    budget_seconds: int | None = None,
) -> dict:
    code, run_root, log_path = run_pilot(
        harness,
        model_id,
        phase=phase,
        smoke=smoke,
        instances=instances,
        budget_seconds=budget_seconds,
    )
    cell_result: dict = {
        "harness": harness,
        "model_id": model_id,
        "pilot_exit": code,
        "pilot_log": log_path,
        "run_root": run_root,
    }
    if smoke and run_root:
        audit = audit_smoke_cell(harness, model_id, run_root)
        cell_result["audit"] = audit
        cell_result["ok"] = audit.get("ok", False)
    else:
        cell_result["ok"] = code == 0
    status = cell_result.get("audit", {}).get("record", {}).get("status", f"exit={code}")
    print(f"  [{harness}/{model_id}] -> {status}", flush=True)
    return cell_result


def run_composer_compare(
    *,
    phase: str,
    instances: list[str] | None,
    budget_seconds: int,
) -> list[dict]:
    """Run Goose ACP then DSH cursor-acp sequentially — never in parallel."""
    results: list[dict] = []
    label = "full input" if not instances else f"{len(instances)} instances"
    print(
        f"\n=== staggered composer compare ({label}, {budget_seconds}s/arm) ===",
        flush=True,
    )
    for harness, model_id in COMPOSER_COMPARE_CELLS:
        print(f"\n--- arm: {harness}/{model_id} ---", flush=True)
        results.append(
            run_cell(
                harness,
                model_id,
                phase=phase,
                smoke=False,
                instances=instances,
                budget_seconds=budget_seconds,
            )
        )
    return results


def run_sequential(
    cells: list[tuple[str, str]],
    phase: str,
    smoke: bool,
    *,
    instances: list[str] | None = None,
    budget_seconds: int | None = None,
) -> list[dict]:
    results: list[dict] = []
    for harness, model_id in cells:
        results.append(
            run_cell(
                harness,
                model_id,
                phase=phase,
                smoke=smoke,
                instances=instances,
                budget_seconds=budget_seconds,
            )
        )
    return results


def run_cells_parallel(
    cells: list[tuple[str, str]],
    phase: str,
    smoke: bool,
    *,
    budget_seconds: int | None = None,
) -> list[dict]:
    """Run arbitrary harness×model cells concurrently (safe when models differ)."""
    label = ", ".join(f"{h}/{m}" for h, m in cells)
    print(f"\n=== parallel cells: {label} ===", flush=True)
    with ThreadPoolExecutor(max_workers=len(cells)) as pool:
        futures = {
            pool.submit(
                run_cell,
                harness,
                model_id,
                phase=phase,
                smoke=smoke,
                budget_seconds=budget_seconds,
            ): (harness, model_id)
            for harness, model_id in cells
        }
        return [future.result() for future in as_completed(futures)]


def run_parallel_pairs(
    cells: list[tuple[str, str]],
    phase: str,
    smoke: bool,
    *,
    stagger_composer: bool = True,
    budget_seconds: int | None = None,
) -> list[dict]:
    """Run one Goose + one DSH arm per model concurrently (3 waves for full panel).

    Composer is staggered by default: both harnesses use cursor-agent and contend if
    run simultaneously.
    """
    by_model: dict[str, list[tuple[str, str]]] = {m: [] for m in MODEL_IDS}
    for harness, model_id in cells:
        if model_id in by_model:
            by_model[model_id].append((harness, model_id))

    results: list[dict] = []
    for model_id in MODEL_IDS:
        pair = by_model.get(model_id, [])
        if not pair:
            continue
        stagger = stagger_composer and model_id == COMPOSER_MODEL_ID
        mode = "staggered" if stagger else "parallel"
        print(
            f"\n=== {mode} pair: {model_id} ({', '.join(h for h, _ in pair)}) ===",
            flush=True,
        )
        if len(pair) == 1 or stagger:
            for harness, mid in pair:
                results.append(
                    run_cell(
                        harness,
                        mid,
                        phase=phase,
                        smoke=smoke,
                        budget_seconds=budget_seconds,
                    )
                )
            continue
        if model_id == COMPOSER_MODEL_ID:
            print(
                "  [WARN] Composer pair running in parallel — cursor-agent contention likely",
                flush=True,
            )
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = {
                pool.submit(
                    run_cell,
                    harness,
                    mid,
                    phase=phase,
                    smoke=smoke,
                    budget_seconds=budget_seconds,
                ): (harness, mid)
                for harness, mid in pair
            }
            for future in as_completed(futures):
                results.append(future.result())
    return results


def audit_smoke_cell(harness: str, model_id: str, run_root: str) -> dict:
    root = Path(run_root)
    rec_path = root / model_id / "recorded.jsonl"
    result: dict = {
        "harness": harness,
        "model_id": model_id,
        "run_root": run_root,
        "ok": False,
        "issues": [],
    }
    if not rec_path.is_file():
        result["issues"].append("missing recorded.jsonl")
        return result
    lines = [ln for ln in rec_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if len(lines) != 1:
        result["issues"].append(f"expected 1 recorded row, got {len(lines)}")
        return result
    rec = json.loads(lines[0])
    result["record"] = rec
    if rec.get("instance_id") != SMOKE_INSTANCE:
        result["issues"].append(f"wrong instance: {rec.get('instance_id')}")
    status = rec.get("status", "")
    if status == "error":
        result["issues"].append(f"error: {rec.get('error', '')[:200]}")
    work_dir = root / model_id / "work" / slugify(SMOKE_INSTANCE)
    if not work_dir.is_dir():
        result["issues"].append("missing work dir")
    else:
        if harness == "goose":
            for name in ("goose.trace.log", "goose.acp.jsonl", "goose.cmd.txt"):
                if not (work_dir / name).is_file():
                    result["issues"].append(f"missing {name}")
        else:
            if not (work_dir / "agent.log").is_file():
                result["issues"].append("missing agent.log")
        patch = work_dir / "solution.patch"
        result["has_patch"] = patch.is_file() and patch.stat().st_size > 0
        if (work_dir / "eval").is_dir():
            result["has_eval"] = True
    result["ok"] = not result["issues"]
    return result


def write_manifest(
    run_dir: Path,
    phase: str,
    cells: list[dict],
    *,
    parallel_pairs: bool = False,
    stagger_composer: bool = True,
) -> None:
    manifest = {
        "phase": phase,
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "git_head": git_head(),
        "smoke_instance": SMOKE_INSTANCE if phase == "smoke" else None,
        "parallel_pairs": parallel_pairs,
        "stagger_composer": stagger_composer if parallel_pairs else None,
        "goose_config": GOOSE_CONFIG.read_text(encoding="utf-8"),
        "dsh_config": DSH_CONFIG.read_text(encoding="utf-8"),
        "cells": cells,
    }
    (run_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def parse_cell(spec: str) -> tuple[str, str]:
    harness, model = spec.split(":", 1)
    if harness not in ("goose", "dsh"):
        raise SystemExit(f"invalid harness in {spec!r}")
    if model not in MODEL_IDS:
        raise SystemExit(f"invalid model in {spec!r}")
    return harness, model


def main() -> int:
    parser = argparse.ArgumentParser(description="Morley Goose ACP vs DSH 1h matrix")
    parser.add_argument(
        "phase",
        choices=("smoke", "full", "composer-compare"),
    )
    parser.add_argument("--only-cell", action="append", default=[], help="goose:model-id")
    parser.add_argument(
        "--parallel-pairs",
        action="store_true",
        help="Run Goose+DSH for each model concurrently (2 workers per model wave)",
    )
    parser.add_argument(
        "--no-stagger-composer",
        action="store_true",
        help="Also run Goose+DSH Composer in parallel (not recommended; cursor-agent contention)",
    )
    parser.add_argument(
        "--all-instances",
        action="store_true",
        help="composer-compare: use full 10-task input instead of the pylint trio",
    )
    parser.add_argument(
        "--budget-seconds",
        type=int,
        default=3600,
        help="Per-arm budget seconds (default 3600; use with full + --only-cell for long runs)",
    )
    parser.add_argument(
        "--only-instance",
        action="append",
        default=[],
        help="composer-compare: restrict to specific instance id(s)",
    )
    parser.add_argument("--skip-cleanup", action="store_true")
    args = parser.parse_args()

    if args.phase == "composer-compare":
        cells = COMPOSER_COMPARE_CELLS
        smoke = False
        if args.only_instance:
            instances = list(args.only_instance)
        elif args.all_instances:
            instances = None
        else:
            instances = COMPOSER_COMPARE_INSTANCES
    else:
        cells = SMOKE_CELLS if not args.only_cell else [parse_cell(c) for c in args.only_cell]
        smoke = args.phase == "smoke"
        instances = None

    ts = time.strftime("%Y%m%d_%H%M%S")
    run_dir = PROJECT_ROOT / "runs" / "morley-1h-matrix" / args.phase / ts
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(GOOSE_CONFIG, run_dir / "goose-pilot-acp.json")
    shutil.copy2(DSH_CONFIG, run_dir / "dsh-pilot.json")

    if not args.skip_cleanup:
        cleanup_stale_agents()
        cleanup_containers()

    stagger_composer = not args.no_stagger_composer
    if args.phase == "composer-compare":
        results = run_composer_compare(
            phase=args.phase,
            instances=instances,
            budget_seconds=args.budget_seconds,
        )
    elif args.parallel_pairs:
        budget = args.budget_seconds if args.phase != "composer-compare" else None
        cross_model = args.only_cell and len({m for _, m in cells}) == len(cells)
        if cross_model and len(cells) > 1:
            results = run_cells_parallel(
                cells,
                phase=args.phase,
                smoke=smoke,
                budget_seconds=budget,
            )
        else:
            results = run_parallel_pairs(
                cells,
                phase=args.phase,
                smoke=smoke,
                stagger_composer=stagger_composer,
                budget_seconds=budget,
            )
    else:
        budget = args.budget_seconds if args.phase != "composer-compare" else None
        results = run_sequential(
            cells,
            phase=args.phase,
            smoke=smoke,
            budget_seconds=budget,
        )

    failed = sum(1 for r in results if not r.get("ok"))

    write_manifest(
        run_dir,
        args.phase,
        results,
        parallel_pairs=args.parallel_pairs,
        stagger_composer=stagger_composer,
    )
    report_path = run_dir / "report.json"
    report = {
        "phase": args.phase,
        "parallel_pairs": args.parallel_pairs,
        "stagger_composer": stagger_composer if args.parallel_pairs else None,
        "run_dir": str(run_dir),
        "cells_total": len(cells),
        "cells_failed": failed,
        "cells_passed": len(cells) - failed,
        "results": results,
    }
    report_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print(f"\nReport: {report_path}")
    print(f"Passed: {report['cells_passed']}/{report['cells_total']}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

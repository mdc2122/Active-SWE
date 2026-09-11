#!/usr/bin/env python3
"""Active-SWE Recorded stage using Goose as the fixed agent harness.

Runs the same task instances and evaluation as the official benchmark, but
replaces in-container Claude Code with host-side `goose run` driving a
network-isolated Docker worktree via `docker exec`.

Usage:
  python scripts/goose_recorded_pilot.py --config config/goose-pilot.json
  python scripts/goose_recorded_pilot.py --config config/goose-pilot.json --limit 1 --only-model deepseek-v4-flash-high
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_ROOT = Path(__file__).resolve().parent
for path in (PROJECT_ROOT, SCRIPTS_ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from active_swe.harness.prompts_paper_aligned import PATCH_GEN_PROMPT
from active_swe.run_recorded import docker_pull
from harness_recorded_common import (
    build_container_prompt,
    decode_subprocess_output,
    evaluate_task,
    extract_patch,
    load_jsonl,
    min_task_budget_seconds,
    sanitize_container_git,
    slugify,
    start_task_container,
)


CURSOR_BILLING_PROVIDERS = frozenset({"cursor-agent", "cursor-acp"})
COMPOSER_REGULAR_MODEL = "composer-2.5"
CURSOR_AUTO_MODEL_ALIASES = frozenset({"", "current", "auto"})
SHIM_BIN = "/Users/Morley/buzz-composer25-regular-shim/bin"


def normalize_cursor_model(provider: str, model: str) -> str:
    if provider in CURSOR_BILLING_PROVIDERS and model in CURSOR_AUTO_MODEL_ALIASES:
        return COMPOSER_REGULAR_MODEL
    return model


def build_goose_env(extra: dict[str, str], provider: str, model: str) -> dict[str, str]:
    """Isolate benchmark goose from Berd/Cursor desktop session routing."""
    model = normalize_cursor_model(provider, model)
    shim = extra.get("GOOSE_SEARCH_PATHS", SHIM_BIN)
    base_path = []
    if shim:
        base_path.append(shim)
    base_path.extend(
        [
            "/Users/Morley/.local/bin",
            "/opt/homebrew/bin",
            "/usr/local/bin",
            "/usr/bin",
            "/bin",
            "/usr/sbin",
            "/sbin",
        ]
    )
    merged: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if upper.startswith("GOOSE_") or upper.startswith("CUSTOM_") or upper.startswith("CHATGPT_CODEX"):
            continue
        if key in {"HOME", "USER", "LOGNAME", "SHELL", "TERM", "LANG", "LC_ALL", "TMPDIR"}:
            merged[key] = value
    merged["PATH"] = ":".join(base_path)
    merged["GOOSE_BIN"] = "/Users/Morley/.local/bin/goose"
    merged.update(extra)
    merged["GOOSE_PROVIDER"] = provider
    merged["GOOSE_MODEL"] = model
    merged["GOOSE_TELEMETRY_ENABLED"] = "false"
    merged.setdefault("GOOSE_MODE", "smart_approve")
    return merged


def run_goose(
    prompt: str,
    provider: str,
    model: str,
    env: dict[str, str],
    max_turns: int,
    timeout_seconds: int,
    log_path: Path,
    mode: str = "run",
    prompt_file: Path | None = None,
) -> tuple[int, str]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    pf = prompt_file or (log_path.parent / "prompt.txt")
    pf.write_text(prompt)

    if mode == "cursor-headless":
        cmd = [
            sys.executable,
            str(PROJECT_ROOT / "scripts" / "cursor_headless_oneshot.py"),
            "--prompt-file",
            str(pf),
            "--log-file",
            str(log_path),
            "--timeout",
            str(timeout_seconds),
            "--model",
            model or "composer-2.5[fast=false]",
            "--cwd",
            str(PROJECT_ROOT),
        ]
        with log_path.open("w") as log:
            log.write(f"# {' '.join(shlex.quote(c) for c in cmd)}\n")
            log.flush()
            try:
                proc = subprocess.run(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    timeout=timeout_seconds,
                    text=True,
                )
                log.write(proc.stdout or "")
                return proc.returncode, proc.stdout or ""
            except subprocess.TimeoutExpired as exc:
                out = decode_subprocess_output(exc.stdout) + decode_subprocess_output(exc.stderr)
                log.write(out)
                log.write("\n[TIMEOUT]\n")
                return 124, out

    merged = build_goose_env(env, provider, model)
    if mode == "acp":
        search_paths = env.get("GOOSE_SEARCH_PATHS", "")
        patch_done = str(log_path.parent / "solution.patch")
        cmd = [
            sys.executable,
            str(PROJECT_ROOT / "scripts" / "goose_acp_oneshot.py"),
            "--prompt-file",
            str(pf),
            "--log-file",
            str(log_path),
            "--trace-file",
            str(log_path.with_suffix(".trace.log")),
            "--jsonl-file",
            str(log_path.with_suffix(".acp.jsonl")),
            "--timeout",
            str(timeout_seconds),
            "--provider",
            provider,
            "--model",
            normalize_cursor_model(provider, model),
            "--cwd",
            str(PROJECT_ROOT),
            "--patch-done-file",
            patch_done,
        ]
        if search_paths:
            cmd.extend(["--search-paths", search_paths])
        cmd_path = log_path.with_suffix(".cmd.txt")
        cmd_path.write_text("# " + " ".join(shlex.quote(c) for c in cmd) + "\n")
        try:
            proc = subprocess.run(
                cmd,
                env=merged,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=timeout_seconds,
                text=True,
            )
            if proc.stderr:
                with log_path.open("a", encoding="utf-8") as log:
                    log.write("\n--- oneshot stderr ---\n")
                    log.write(proc.stderr)
            return proc.returncode, proc.stderr or ""
        except subprocess.TimeoutExpired as exc:
            err = decode_subprocess_output(exc.stderr)
            with log_path.open("a", encoding="utf-8") as log:
                log.write("\n[TIMEOUT]\n")
                if err:
                    log.write(err)
            return 124, err

    goose = merged.get("GOOSE_BIN", "/Users/Morley/.local/bin/goose")
    cmd = [
        goose,
        "run",
        "--provider",
        provider,
        "--model",
        model,
        "--max-turns",
        str(max_turns),
        "--quiet",
        "--no-session",
        "--no-profile",
        "--with-builtin",
        "developer",
        "-i",
        str(pf),
    ]

    with log_path.open("w") as log:
        log.write(f"# {' '.join(shlex.quote(c) for c in cmd)}\n")
        log.flush()
        try:
            proc = subprocess.run(
                cmd,
                env=merged,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout_seconds,
                text=True,
            )
            log.write(proc.stdout or "")
            return proc.returncode, proc.stdout or ""
        except subprocess.TimeoutExpired as exc:
            out = decode_subprocess_output(exc.stdout) + decode_subprocess_output(exc.stderr)
            log.write(out)
            log.write("\n[TIMEOUT]\n")
            return 124, out


def run_model_arm(
    model_cfg: dict,
    tasks: list[dict],
    run_root: Path,
    max_turns: int,
    timeout_seconds: int,
    model_budget_seconds: int = 0,
) -> dict:
    model_id = model_cfg["id"]
    provider = model_cfg["provider"]
    model = model_cfg["model"]
    env = dict(model_cfg.get("env") or {})
    if env_file := model_cfg.get("env_file"):
        for line in Path(env_file).read_text().splitlines():
            line = line.strip()
            if line.startswith("export "):
                line = line[len("export ") :]
            if "=" in line and not line.startswith("#"):
                k, v = line.split("=", 1)
                env.setdefault(k, v.strip("'\""))

    out_dir = run_root / model_id
    out_dir.mkdir(parents=True, exist_ok=True)
    results_path = out_dir / "recorded.jsonl"
    metrics = {
        "model_id": model_id,
        "provider": provider,
        "goose_model": model,
        "tasks": 0,
        "resolved": 0,
        "failed": 0,
        "model_budget_seconds": model_budget_seconds,
        "elapsed_seconds": 0,
        "budget_exhausted": False,
    }
    arm_start = time.time()
    min_task_budget = min_task_budget_seconds(model_budget_seconds)

    def remaining_seconds() -> int | None:
        if model_budget_seconds <= 0:
            return None
        return max(0, model_budget_seconds - int(time.time() - arm_start))

    with results_path.open("w") as results_fh:
        for task in tasks:
            left = remaining_seconds()
            if left is not None and left <= 0:
                metrics["budget_exhausted"] = True
                print(f"[{model_id}] model budget exhausted ({model_budget_seconds}s)", flush=True)
                break
            if min_task_budget and left is not None and left < min_task_budget:
                metrics["budget_exhausted"] = True
                print(
                    f"[{model_id}] stopping with {left}s left (< {min_task_budget}s minimum per task)",
                    flush=True,
                )
                break

            instance_id = task["instance_id"]
            image = task.get("image", "")
            metrics["tasks"] += 1
            budget_note = f" ({left}s left)" if left is not None else ""
            print(f"[{model_id}] {instance_id} ...{budget_note}", flush=True)

            if not image:
                rec = {"instance_id": instance_id, "status": "no_image"}
                results_fh.write(json.dumps(rec) + "\n")
                metrics["failed"] += 1
                continue

            if not docker_pull(image):
                print(f"  [WARN] pull failed for {image}")

            work_dir = out_dir / "work" / slugify(instance_id)
            work_dir.mkdir(parents=True, exist_ok=True)
            patch_path = work_dir / "solution.patch"
            goose_log = work_dir / "goose.log"
            container = f"goose-aswe-{slugify(instance_id)}"

            try:
                start_task_container(container, image)
                sanitize_container_git(container)

                base_prompt = PATCH_GEN_PROMPT.render(
                    files_pending_review=task.get("files_pending_review", [])
                )
                prompt = build_container_prompt(base_prompt, container, patch_path, "Goose")
                (work_dir / "prompt.txt").write_text(prompt)

                task_timeout = timeout_seconds
                if left is not None:
                    task_timeout = min(timeout_seconds, max(60, left - 30))

                goose_code, _ = run_goose(
                    prompt=prompt,
                    provider=provider,
                    model=model,
                    env=env,
                    max_turns=max_turns,
                    timeout_seconds=task_timeout,
                    log_path=goose_log,
                    mode=model_cfg.get("mode", "run"),
                    prompt_file=work_dir / "prompt.txt",
                )
                patch = extract_patch(container, patch_path)
                if not patch.strip():
                    rec = {
                        "instance_id": instance_id,
                        "status": "no_patch_gen",
                        "goose_exit": goose_code,
                    }
                    metrics["failed"] += 1
                else:
                    (work_dir / "solution.patch").write_text(patch)
                    rec = evaluate_task(task, patch, work_dir)
                    rec["goose_exit"] = goose_code
                    if rec.get("resolved"):
                        metrics["resolved"] += 1
                    elif rec.get("status") not in ("resolved",):
                        metrics["failed"] += 1
            except Exception as exc:
                rec = {"instance_id": instance_id, "status": "error", "error": str(exc)}
                metrics["failed"] += 1
            finally:
                subprocess.run(["docker", "rm", "-f", container], capture_output=True)

            results_fh.write(json.dumps(rec) + "\n")
            results_fh.flush()
            print(f"  -> {rec.get('status')}", flush=True)

    metrics["elapsed_seconds"] = int(time.time() - arm_start)
    metrics["resolve_rate"] = (
        metrics["resolved"] / metrics["tasks"] if metrics["tasks"] else 0.0
    )
    (out_dir / "metrics.json").write_text(json.dumps(metrics, indent=2) + "\n")
    return metrics


def main() -> int:
    parser = argparse.ArgumentParser(description="Active-SWE Recorded pilot via Goose harness")
    parser.add_argument("--config", default="config/goose-pilot.json")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--only-model", action="append", default=[])
    parser.add_argument("--only-instance", action="append", default=[])
    parser.add_argument("--max-turns", type=int, default=0)
    parser.add_argument("--timeout-seconds", type=int, default=0)
    parser.add_argument("--model-budget-seconds", type=int, default=0)
    args = parser.parse_args()

    cfg_path = (PROJECT_ROOT / args.config).resolve()
    cfg = json.loads(cfg_path.read_text())
    input_path = (PROJECT_ROOT / cfg["input"]).resolve()
    if not input_path.is_file():
        raise SystemExit(f"input not found: {input_path}")

    tasks = load_jsonl(input_path)
    if args.only_instance:
        allowed_instances = set(args.only_instance)
        tasks = [t for t in tasks if t.get("instance_id") in allowed_instances]
    limit = args.limit or int(cfg.get("limit") or 0)
    if limit > 0:
        tasks = tasks[:limit]

    ts = time.strftime("%Y%m%d_%H%M%S")
    run_root = (PROJECT_ROOT / cfg.get("output_root", "runs/goose-pilot") / cfg.get("id", "pilot") / ts).resolve()
    run_root.mkdir(parents=True, exist_ok=True)
    (run_root / "input.jsonl").write_text("\n".join(json.dumps(t) for t in tasks) + "\n")

    max_turns = args.max_turns or int(cfg.get("max_turns", 100))
    timeout_seconds = args.timeout_seconds or int(cfg.get("timeout_seconds", 3600))
    model_budget_seconds = args.model_budget_seconds or int(cfg.get("model_budget_seconds", 0))

    models = cfg.get("models", [])
    if args.only_model:
        allowed = set(args.only_model)
        models = [m for m in models if m["id"] in allowed]

    summary = []
    for model_cfg in models:
        print(f"\n=== Goose harness: {model_cfg['id']} ({model_cfg['provider']} / {model_cfg['model']}) ===")
        if model_budget_seconds:
            print(f"    budget: {model_budget_seconds}s per model")
        metrics = run_model_arm(
            model_cfg, tasks, run_root, max_turns, timeout_seconds, model_budget_seconds
        )
        summary.append(metrics)
        print(json.dumps(metrics, indent=2))

    (run_root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(f"\nDone. Run root: {run_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

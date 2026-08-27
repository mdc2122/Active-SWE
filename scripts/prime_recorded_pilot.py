#!/usr/bin/env python3
"""Active-SWE Recorded stage using Prime Agent as the fixed agent harness.

Mirrors goose_recorded_pilot.py: same Docker task containers and evaluation,
but drives agents through headless `prime-agent --mode json`.

Usage:
  python scripts/prime_recorded_pilot.py --config config/prime-pilot-composer-15m.json
  python scripts/prime_recorded_pilot.py --config config/prime-pilot-composer-15m.json --only-model composer-25-regular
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


def build_prime_env(extra: dict[str, str]) -> dict[str, str]:
    base_path = [
        "/opt/homebrew/bin",
        "/Users/Morley/.local/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    merged: dict[str, str] = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if key in {"HOME", "USER", "LOGNAME", "SHELL", "TERM", "LANG", "LC_ALL", "TMPDIR"}:
            merged[key] = value
        elif upper.startswith("CLIPROXY_") or upper.startswith("CUSTOM_"):
            merged[key] = value
        elif (
            upper.startswith("PRIME_ACP_")
            or upper.startswith("CURSOR_ACP_")
            or upper.startswith("PRIME_CURSOR_ACP_")
            or key in {"PRIME_AGENT_BIN", "PRIME_AGENT_SESSION_DIR"}
        ):
            merged[key] = value
        elif upper.endswith("_API_KEY"):
            merged[key] = value
    merged["PATH"] = ":".join(base_path)
    merged["PRIME_AGENT_TELEMETRY_DISABLED"] = "1"
    merged.update(extra)
    return merged


def run_prime(
    prompt_file: Path,
    provider: str,
    model: str,
    env: dict[str, str],
    max_turns: int,
    timeout_seconds: int,
    log_path: Path,
    patch_done_file: Path | None = None,
    thinking: str | None = None,
) -> tuple[int, str]:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        str(PROJECT_ROOT / "scripts" / "prime_agent_oneshot.py"),
        "--prompt-file",
        str(prompt_file),
        "--log-file",
        str(log_path),
        "--timeout",
        str(timeout_seconds),
        "--provider",
        provider,
        "--model",
        model,
        "--max-turns",
        str(max_turns),
        "--cwd",
        str(PROJECT_ROOT),
    ]
    if patch_done_file:
        cmd.extend(["--patch-done-file", str(patch_done_file)])
    if thinking:
        cmd.extend(["--thinking", str(thinking)])
    merged = build_prime_env(env)
    with log_path.open("w", encoding="utf-8") as log:
        log.write(f"# {' '.join(shlex.quote(c) for c in cmd)}\n")
        log.flush()
        try:
            proc = subprocess.run(
                cmd,
                env=merged,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout_seconds + 60,
                text=True,
            )
            log.write(proc.stdout or "")
            return proc.returncode, proc.stdout or ""
        except subprocess.TimeoutExpired as exc:
            out = decode_subprocess_output(exc.stdout) + decode_subprocess_output(exc.stderr)
            log.write(out)
            log.write("\n[TIMEOUT]\n")
            return 124, out


FULFILL_LOG_NAME = ".prime-kernel-fulfill.jsonl"


def _kernel_fulfill_enabled(env: dict[str, str]) -> bool:
    flag = env.get("PRIME_ACP_KERNEL_FULFILL") or os.environ.get("PRIME_ACP_KERNEL_FULFILL")
    return flag == "1"


def rotate_shared_fulfill_log() -> None:
    """Move a stale shared kernel-fulfill log aside (append timestamp suffix).

    run_prime launches prime with --cwd PROJECT_ROOT, so the kernel-fulfill
    extension writes its jsonl at PROJECT_ROOT; rotate it per task so records
    from consecutive tasks never mix.
    """
    shared = PROJECT_ROOT / FULFILL_LOG_NAME
    if shared.exists():
        shared.rename(shared.with_name(f"{FULFILL_LOG_NAME}.{time.strftime('%Y%m%d_%H%M%S')}"))


def collect_shared_fulfill_log(work_dir: Path) -> None:
    """Move the shared kernel-fulfill log into a task's work dir for reporting."""
    shared = PROJECT_ROOT / FULFILL_LOG_NAME
    if shared.exists():
        shared.rename(work_dir / FULFILL_LOG_NAME)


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

    out_dir = run_root / model_id
    out_dir.mkdir(parents=True, exist_ok=True)
    results_path = out_dir / "recorded.jsonl"
    metrics = {
        "model_id": model_id,
        "provider": provider,
        "prime_model": model,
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

    with results_path.open("w", encoding="utf-8") as results_fh:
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
            fulfill_log = _kernel_fulfill_enabled(env)
            if fulfill_log:
                rotate_shared_fulfill_log()
            patch_path = work_dir / "solution.patch"
            prime_log = work_dir / "prime.log"
            container = f"prime-aswe-{slugify(model_id)}-{slugify(instance_id)}"

            try:
                start_task_container(container, image)
                sanitize_container_git(container)

                base_prompt = PATCH_GEN_PROMPT.render(
                    files_pending_review=task.get("files_pending_review", [])
                )
                prompt = build_container_prompt(base_prompt, container, patch_path, "Prime Agent")
                prompt_file = work_dir / "prompt.txt"
                prompt_file.write_text(prompt)

                task_timeout = timeout_seconds
                if left is not None:
                    task_timeout = min(timeout_seconds, max(60, left - 30))

                prime_code, _ = run_prime(
                    prompt_file=prompt_file,
                    provider=provider,
                    model=model,
                    env=env,
                    max_turns=max_turns,
                    timeout_seconds=task_timeout,
                    log_path=prime_log,
                    patch_done_file=patch_path,
                    thinking=model_cfg.get("thinking") or model_cfg.get("reasoning_effort"),
                )
                patch = extract_patch(container, patch_path)
                if not patch.strip():
                    rec = {
                        "instance_id": instance_id,
                        "status": "no_patch_gen",
                        "agent_exit": prime_code,
                    }
                    metrics["failed"] += 1
                else:
                    (work_dir / "solution.patch").write_text(patch)
                    rec = evaluate_task(task, patch, work_dir)
                    rec["agent_exit"] = prime_code
                    if rec.get("resolved"):
                        metrics["resolved"] += 1
                    elif rec.get("status") not in ("resolved",):
                        metrics["failed"] += 1
            except Exception as exc:
                rec = {"instance_id": instance_id, "status": "error", "error": str(exc)}
                metrics["failed"] += 1
            finally:
                if fulfill_log:
                    collect_shared_fulfill_log(work_dir)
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
    parser = argparse.ArgumentParser(description="Active-SWE Recorded pilot via Prime Agent harness")
    parser.add_argument("--config", default="config/prime-pilot-composer-15m.json")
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
    cfg_instances = cfg.get("only_instances") or []
    if args.only_instance:
        allowed_instances = set(args.only_instance)
    elif cfg_instances:
        allowed_instances = set(cfg_instances)
    else:
        allowed_instances = set()
    if allowed_instances:
        tasks = [t for t in tasks if t.get("instance_id") in allowed_instances]
    limit = args.limit or int(cfg.get("limit") or 0)
    if limit > 0:
        tasks = tasks[:limit]

    ts = time.strftime("%Y%m%d_%H%M%S")
    run_root = (
        PROJECT_ROOT / cfg.get("output_root", "runs/prime-pilot") / cfg.get("id", "pilot") / ts
    ).resolve()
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
        print(
            f"\n=== Prime Agent harness: {model_cfg['id']} "
            f"({model_cfg['provider']} / {model_cfg['model']}) ==="
        )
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

#!/usr/bin/env python3
"""Active-SWE Recorded stage using OMP (`omp -p`) as the fixed agent harness.

Mirrors prime_recorded_pilot.py: same Docker task containers and evaluation,
but drives agents through headless `omp -p --model <id> --thinking <level>`.

Usage:
  python scripts/omp_recorded_pilot.py --config config/omp-pilot-muse-spark-20m.json
  python scripts/omp_recorded_pilot.py --config config/omp-pilot-muse-spark-20m.json --only-model muse-spark-13-xhigh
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


def run_omp(
    prompt_file: Path,
    omp_model: str,
    env: dict[str, str],
    timeout_seconds: int,
    log_path: Path,
    thinking: str | None = None,
    advisor: bool = False,
) -> tuple[int, str]:
    session_dir = log_path.parent / "omp-session"
    cmd = [
        "omp",
        "-p",
        "--session-dir",
        str(session_dir),
        "--print-thoughts",
        "--model",
        omp_model,
        "--auto-approve",
        "--max-time",
        str(timeout_seconds),
    ]
    if thinking:
        cmd.extend(["--thinking", str(thinking)])
    if advisor:
        cmd.append("--advisor")
    cmd.append(f"@{prompt_file}")
    merged = os.environ.copy()
    merged.update(env)
    with log_path.open("w", encoding="utf-8") as log:
        log.write(f"# {' '.join(shlex.quote(c) for c in cmd)}\n")
        log.flush()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(PROJECT_ROOT),
                env=merged,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                timeout=timeout_seconds + 120,
                text=True,
            )
            log.write(proc.stdout or "")
            return proc.returncode, proc.stdout or ""
        except subprocess.TimeoutExpired as exc:
            out = decode_subprocess_output(exc.stdout) + decode_subprocess_output(exc.stderr)
            log.write(out)
            log.write("\n[TIMEOUT]\n")
            return 124, out


def _fail_count(rec: dict) -> int:
    return len(rec.get("f2p_failed") or []) + len(rec.get("p2p_failed") or [])


def build_retry_prompt(
    container: str, patch_path: Path, first_patch: str, rec: dict
) -> str:
    f2p = rec.get("f2p_failed") or []
    p2p = rec.get("p2p_failed") or []
    return f"""### Retry After Failed Evaluation (OMP harness)
Your previous patch was evaluated against the reference tests and FAILED.
The same container `{container}` is still up at `/testbed` with your changes applied.

Previous patch (already applied in the container):
```diff
{first_patch[:12000]}
```

Evaluation result:
- F2P tests still failing (must fix): {json.dumps(f2p)[:2000]}
- P2P regressions YOU introduced (must un-break): {json.dumps(p2p)[:2000]}

Instructions: inspect the failures inside the container, revise the fix
(narrow the diff if you broke passing tests), and write the updated unified
diff to the host path below (run on host):
```bash
docker exec -w /testbed {container} bash -lc 'git --no-pager diff' > {patch_path}
```

Then stop. Do not substitute a prose summary for the patch file.
"""

def run_model_arm(
    model_cfg: dict,
    tasks: list[dict],
    run_root: Path,
    timeout_seconds: int,
    model_budget_seconds: int = 0,
) -> dict:
    model_id = model_cfg["id"]
    omp_model = model_cfg["omp_model"]
    env = dict(model_cfg.get("env") or {})

    out_dir = run_root / model_id
    out_dir.mkdir(parents=True, exist_ok=True)
    results_path = out_dir / "recorded.jsonl"
    metrics = {
        "model_id": model_id,
        "provider": "omp",
        "omp_model": omp_model,
        "thinking": model_cfg.get("thinking"),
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
            patch_path = work_dir / "solution.patch"
            omp_log = work_dir / "omp.log"
            container = f"omp-aswe-{slugify(model_id)}-{slugify(instance_id)}"

            try:
                start_task_container(container, image)
                sanitize_container_git(container)

                base_prompt = PATCH_GEN_PROMPT.render(
                    files_pending_review=task.get("files_pending_review", [])
                )
                prompt = build_container_prompt(base_prompt, container, patch_path, "OMP")
                prompt_file = work_dir / "prompt.txt"
                prompt_file.write_text(prompt)

                task_timeout = timeout_seconds
                if left is not None:
                    task_timeout = min(timeout_seconds, max(60, left - 30))

                omp_code, _ = run_omp(
                    prompt_file=prompt_file,
                    omp_model=omp_model,
                    env=env,
                    timeout_seconds=task_timeout,
                    log_path=omp_log,
                    thinking=model_cfg.get("thinking"),
                    advisor=bool(model_cfg.get("advisor")),
                )
                patch = extract_patch(container, patch_path)
                if not patch.strip():
                    rec = {
                        "instance_id": instance_id,
                        "status": "no_patch_gen",
                        "agent_exit": omp_code,
                    }
                    metrics["failed"] += 1
                else:
                    (work_dir / "solution.patch").write_text(patch)
                    rec = evaluate_task(task, patch, work_dir)
                    rec["agent_exit"] = omp_code
                    if (
                        not rec.get("resolved")
                        and model_cfg.get("retry_failed")
                        and rec.get("eval_ok")
                    ):
                        print(f"  -> retrying with eval feedback", flush=True)
                        retry_prompt_file = work_dir / "prompt.retry.txt"
                        retry_prompt_file.write_text(
                            build_retry_prompt(container, patch_path, patch, rec)
                        )
                        retry_log = work_dir / "omp.retry.log"
                        retry_code, _ = run_omp(
                            prompt_file=retry_prompt_file,
                            omp_model=omp_model,
                            env=env,
                            timeout_seconds=task_timeout,
                            log_path=retry_log,
                            thinking=model_cfg.get("thinking"),
                            advisor=bool(model_cfg.get("advisor")),
                        )
                        retry_patch = extract_patch(container, patch_path)
                        if retry_patch.strip():
                            (work_dir / "solution.retry.patch").write_text(retry_patch)
                            rec2 = evaluate_task(task, retry_patch, work_dir)
                            rec2["agent_exit"] = retry_code
                            rec2["retry_of"] = rec.get("status")
                            metrics["retries"] = metrics.get("retries", 0) + 1
                            if rec2.get("resolved") or _fail_count(
                                rec2
                            ) < _fail_count(rec):
                                (work_dir / "solution.patch").write_text(retry_patch)
                                if rec2.get("resolved"):
                                    metrics["resolved_on_retry"] = (
                                        metrics.get("resolved_on_retry", 0) + 1
                                    )
                                rec = rec2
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
    parser = argparse.ArgumentParser(description="Active-SWE Recorded pilot via OMP harness")
    parser.add_argument("--config", default="config/omp-pilot-muse-spark-20m.json")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--only-model", action="append", default=[])
    parser.add_argument("--only-instance", action="append", default=[])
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
        PROJECT_ROOT / cfg.get("output_root", "runs/omp-pilot") / cfg.get("id", "pilot") / ts
    ).resolve()
    run_root.mkdir(parents=True, exist_ok=True)
    (run_root / "input.jsonl").write_text("\n".join(json.dumps(t) for t in tasks) + "\n")

    timeout_seconds = args.timeout_seconds or int(cfg.get("timeout_seconds", 240))
    model_budget_seconds = args.model_budget_seconds or int(cfg.get("model_budget_seconds", 0))

    models = cfg.get("models", [])
    if args.only_model:
        allowed = set(args.only_model)
        models = [m for m in models if m["id"] in allowed]

    summary = []
    for model_cfg in models:
        print(
            f"\n=== OMP harness: {model_cfg['id']} "
            f"({model_cfg['omp_model']} / thinking={model_cfg.get('thinking')}) ==="
        )
        if model_budget_seconds:
            print(f"    budget: {model_budget_seconds}s per model")
        metrics = run_model_arm(
            model_cfg, tasks, run_root, timeout_seconds, model_budget_seconds
        )
        summary.append(metrics)
        print(json.dumps(metrics, indent=2))

    (run_root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(f"\nDone. Run root: {run_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Shared Active-SWE Recorded-stage helpers for alternate agent harnesses."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from active_swe.harness.grading import (
    evaluate_patch_against_gt,
    evaluate_patch_against_gt_parsed,
    parse_and_prepare_after_only,
)
from active_swe.run_recorded import SANITIZE_GIT_BASH, docker_pull, run_eval_container


def load_jsonl(path: Path) -> list[dict]:
    rows = []
    with path.open() as fh:
        for line in fh:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def slugify(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_.-]+", "-", name)[:48]


def decode_subprocess_output(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return value


def start_task_container(container: str, image: str) -> None:
    subprocess.run(["docker", "rm", "-f", container], capture_output=True)
    code = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            container,
            "--network",
            "none",
            "--memory",
            "8g",
            "--cpus",
            "4",
            "-w",
            "/testbed",
            image,
            "sleep",
            "7200",
        ],
        capture_output=True,
        text=True,
    ).returncode
    if code != 0:
        raise RuntimeError(f"failed to start container {container} for {image}")


def docker_exec(container: str, script: str, timeout: int = 600) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["docker", "exec", container, "bash", "-lc", script],
            capture_output=True,
            timeout=timeout,
            text=True,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "TIMEOUT"


def sanitize_container_git(container: str) -> None:
    docker_exec(container, SANITIZE_GIT_BASH, timeout=300)


def build_container_prompt(base_prompt: str, container: str, patch_path: Path, harness: str) -> str:
    wrapper = f"""
### Execution Environment ({harness} harness)
You are running on the **host**. The repository lives inside Docker container `{container}` at `/testbed`.

**Every shell command that touches the repo MUST run inside the container:**
```bash
docker exec -w /testbed {container} bash -lc 'YOUR_COMMAND'
```

- Use non-interactive commands only.
- Put temporary scripts under `/testbed/.active-swe-tmp` inside the container.
- Do not use network tools inside the container.

When fixes are complete, write the unified diff to the host path below (run on host):
```bash
docker exec -w /testbed {container} bash -lc 'git --no-pager diff' > {patch_path}
```

Then stop. Do not substitute a prose summary for the patch file.

---
"""
    return wrapper + base_prompt


def extract_patch(container: str, patch_path: Path) -> str:
    patch_path.parent.mkdir(parents=True, exist_ok=True)
    _code, out, _err = docker_exec(container, "git --no-pager diff", timeout=120)
    text = out if out.strip() else ""
    if not text and patch_path.is_file():
        text = patch_path.read_text()
    if text.strip():
        patch_path.write_text(text)
    return text


def strict_is_resolved(
    gt_f2p: list[str],
    gt_p2p: list[str],
    f2p_passed: list[str],
    f2p_failed: list[str],
    p2p_failed: list[str],
) -> bool:
    """Match Active-SWE paper Resolved: all GT F2P pass and all GT P2P still pass."""
    if f2p_failed or p2p_failed:
        return False
    if set(gt_f2p) - set(f2p_passed):
        return False
    # p2p_failed empty means every non-flaky GT P2P test still passes.
    return not gt_p2p or not p2p_failed


def evaluate_task(task: dict, patch: str, work_dir: Path) -> dict:
    instance_id = task["instance_id"]
    eval_dir = work_dir / "eval"
    eval_ok, after_log = run_eval_container(
        instance_id=instance_id,
        image_name=task["image"],
        base_commit=task.get("base_commit", ""),
        output_dir=str(eval_dir),
        eval_script=task.get("eval_script", ""),
        solution_patch=patch,
        network="none",
        sanitize_git=True,
    )
    gt_f2p = task.get("FAIL_TO_PASS", [])
    gt_p2p = task.get("PASS_TO_PASS", [])
    language = task.get("language", "")
    test_framework = task.get("test_framework", "")
    log_parser = task.get("log_parser", "")

    if not eval_ok:
        status = "eval_failed"
        if (eval_dir / "patch_apply_failed.log").is_file():
            status = "code_patch_apply_failed"
        return {
            "instance_id": instance_id,
            "status": status,
            "eval_ok": False,
            "patch_nonempty": bool(patch.strip()),
        }

    after_real = {}
    if after_log:
        try:
            after_real, _ = parse_and_prepare_after_only(
                after_log,
                language=language,
                test_framework=test_framework,
                log_parser=log_parser,
            )
        except Exception as exc:
            print(f"[PARSE_ERROR] {instance_id}: {exc}")

    if after_real:
        eval_result = evaluate_patch_against_gt_parsed(gt_f2p, gt_p2p, after_real)
    else:
        eval_result = evaluate_patch_against_gt(
            gt_f2p,
            gt_p2p,
            after_log,
            language=language,
            test_framework=test_framework,
            log_parser=log_parser,
        )

    resolved = strict_is_resolved(
        gt_f2p,
        gt_p2p,
        eval_result.get("f2p_passed", []),
        eval_result.get("f2p_failed", []),
        eval_result.get("p2p_failed", []),
    )
    return {
        "instance_id": instance_id,
        "status": "resolved" if resolved else "unresolved",
        "eval_ok": True,
        "resolved": resolved,
        "f2p_passed": eval_result.get("f2p_passed", []),
        "f2p_failed": eval_result.get("f2p_failed", []),
        "p2p_passed": eval_result.get("p2p_passed", []),
        "p2p_failed": eval_result.get("p2p_failed", []),
    }


def min_task_budget_seconds(model_budget_seconds: int) -> int:
    """Do not start a task unless this many seconds remain in the model budget."""
    if model_budget_seconds <= 0:
        return 0
    return min(300, model_budget_seconds // 3)

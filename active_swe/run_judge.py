"""
Judge Runner

Use a model to judge whether a Potential-stage test patch provides evidence for
an effective bug revealed by a predicted code patch.

Input:
  --input       Potential result JSONL (predict_patch, test_patch, FAIL_TO_PASS)
  --input-data  downloaded Active-SWE instance JSONL (image, base_commit, and evaluation fields)
Output:
  --output      Judge result JSONL with evidence for Revealed

Usage:
  python -m active_swe.run_judge \
    --input potential_result.jsonl \
    --input-data input.jsonl \
    --output judge_result.jsonl \
    --model <model-name> \
    --base-url URL \
    --tools-dir ./claude-tools \
    --concurrency 4

Prerequisites:
  - A running Docker Engine
  - Task images available locally, or use --pull
  - A local Claude Code CLI directory containing claude
"""

import argparse
import ast
import copy
import json
import os
import resource
import re
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock

from .harness import get_thinking_tokens, REINIT_ENV_BASH, SANITIZE_GIT_BASH
from .harness.prompts_paper_aligned import EFF_TEST_EVAL_PROMPT as PROMPT
from .claude_tools import resolve_tools_dir
from .container_paths import (
    OUTPUT_DIR as CONTAINER_OUTPUT_DIR,
    TEMP_DIR as CONTAINER_TEMP_DIR,
    TOOLS_DIR as CONTAINER_TOOLS_DIR,
    image_workdir,
    resolve_mount_target,
)
from .model_env import model_env_file


def instance_key(rec: dict) -> str:
    iid = rec.get("instance_id", "")
    split = rec.get("set", "")
    return f"{split}:{iid}" if split else iid


def path_key(rec: dict) -> str:
    key = instance_key(rec)
    return re.sub(r"[^A-Za-z0-9_.-]+", "__", key).strip("._-") or "unknown"



# =============================================================================
# Post-processing
# =============================================================================
def _make_empty_result(instance_id, eval_error="no_eval_result"):
    """Return the minimal Judge result used for failed or skipped rows."""
    return {
        "instance_id": instance_id,
        "bugs": [],
        "f2p_evaluation": [],
        "f2p_id_map": {},
        "all_effective_bugs_validated_by_f2p": False,
        "eval_error": eval_error,
    }


def _postprocess_eval_result(result, instance_id, f2p_tests=None):
    if f2p_tests is None:
        f2p_tests = []

    if result.get("eval_error"):
        return _make_empty_result(instance_id, str(result.get("eval_error")))

    effective_bugs = [b for b in result.get("bugs", []) if b.get("effective", True)]
    effective_bug_ids = {b["bug_id"] for b in effective_bugs}

    f2p_eval = result.get("f2p_evaluation", [])
    if not isinstance(f2p_eval, list):
        f2p_eval = []

    f2p_id_map = {str(i+1): t for i, t in enumerate(f2p_tests)}
    if f2p_tests:
        resolved_eval = []
        for entry in f2p_eval:
            if not isinstance(entry, dict):
                continue
            test_id = entry.get("test_id")
            if test_id is None:
                name = entry.get("test_name", "").strip()
                if name and name in set(f2p_tests):
                    resolved_eval.append(entry)
                continue
            try:
                idx = int(test_id) - 1
            except (ValueError, TypeError):
                continue
            if 0 <= idx < len(f2p_tests):
                entry["test_name"] = f2p_tests[idx]
                resolved_eval.append(entry)
        f2p_eval = resolved_eval
    else:
        f2p_eval = []

    f2p_validated_bug_ids = set()
    for entry in f2p_eval:
        if not isinstance(entry, dict):
            continue
        if entry.get("is_effective", False):
            bug_id = entry.get("validates_bug_id")
            if bug_id is not None:
                f2p_validated_bug_ids.add(bug_id)

    all_validated_by_f2p = bool(effective_bug_ids) and effective_bug_ids.issubset(f2p_validated_bug_ids)

    # Keep only judge evidence plus the boolean consumed by the paper metric.
    return {
        "instance_id": instance_id,
        "bugs": result.get("bugs", []),
        "f2p_evaluation": f2p_eval,
        "f2p_id_map": f2p_id_map,
        "all_effective_bugs_validated_by_f2p": all_validated_by_f2p,
        "eval_error": result.get("eval_error"),
    }


# =============================================================================
# Thinking tokens


# =============================================================================
# Docker helpers
# =============================================================================
def docker_run(image: str, command: str, volumes: dict = None,
               workdir: str = ".", env: dict = None,
               env_file: str = "",
               timeout: int = 7200, remove: bool = True,
               memory: str = "16g", cpus: str = "4",
               network: str = "none") -> tuple:
    """Run a container with paths derived from image metadata at runtime."""
    cmd = ["docker", "run"]
    if network:
        cmd.extend(["--network", network])
    if remove:
        cmd.append("--rm")
    cmd.extend(["--memory", memory, "--cpus", cpus])
    if workdir:
        selected_workdir = (
            image_workdir(image)
            if workdir == "."
            else resolve_mount_target(image, workdir)
        )
        cmd.extend(["--workdir", selected_workdir])
    if env:
        for k, v in env.items():
            cmd.extend(["--env", f"{k}={v}"])
    if env_file:
        cmd.extend(["--env-file", env_file])
    if volumes:
        for host_path, container_path in volumes.items():
            abs_host = os.path.abspath(host_path)
            if not os.path.exists(abs_host):
                os.makedirs(abs_host, exist_ok=True)
            target = resolve_mount_target(image, container_path)
            cmd.extend(["-v", f"{abs_host}:{target}"])
    cmd.extend([image, "bash", "-c", command])
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=timeout, text=True)
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "TIMEOUT"
    except Exception as exc:
        return -1, "", type(exc).__name__


def run_judge_container(
    instance_id: str,
    image_name: str,
    base_commit: str,
    output_dir: str,
    prompt_text: str,
    predict_patch: str,
    test_patch: str,
    api_key: str = "",
    base_url: str = "",
    model: str = "claude-sonnet-4-6",
    thinking_tokens: int = 63000,
    max_turns: int = 300,
    claude_timeout_seconds: int = 5400,
    tools_dir: str = "",
    network: str = "none",
    sanitize_git: bool = False,
) -> tuple[bool, str]:
    """Run Judge evaluation in Docker: Claude Code reads patches and writes eval_result.json.

    Returns (success, eval_result_json_str).
    """
    os.makedirs(output_dir, exist_ok=True)

    # Write patch files + prompt to output dir
    with open(os.path.join(output_dir, "predict_patch.diff"), "w") as f:
        f.write(predict_patch)
    with open(os.path.join(output_dir, "test_patch.diff"), "w") as f:
        f.write(test_patch)
    with open(os.path.join(output_dir, "prompt.txt"), "w") as f:
        f.write(prompt_text)

    # Mount protocol names are resolved from the image workdir at runtime.
    volumes = {output_dir: CONTAINER_OUTPUT_DIR}
    tools_dir = resolve_tools_dir(tools_dir)
    if tools_dir and os.path.isdir(tools_dir):
        volumes[tools_dir] = f"{CONTAINER_TOOLS_DIR}:ro"

    sanitize_call = "_sanitize_git_repo\n" if sanitize_git else ""
    runner_script = f'''set -uo pipefail
OUTPUT_DIR="{CONTAINER_OUTPUT_DIR}"
TEMP_DIR="{CONTAINER_TEMP_DIR}"
BASE_COMMIT="{base_commit}"
{SANITIZE_GIT_BASH}

cleanup() {{
    if [ -f "$TEMP_DIR/eval_result.json" ]; then
        cp "$TEMP_DIR/eval_result.json" "${{OUTPUT_DIR}}/eval_result.json"
        echo "Copied eval_result.json"
    else
        echo "WARNING: eval_result.json was not generated"
    fi
    touch "${{OUTPUT_DIR}}/.eval_done"
    rm -f "${{OUTPUT_DIR}}/.cc_running" 2>&- || true
    find "${{OUTPUT_DIR}}" -type f \
        ! -name "eval_result.json" \
        ! -name "claude.log" \
        ! -name "claude_stderr.log" \
        ! -name "trajectories.jsonl" \
        ! -name ".eval_done" \
        -delete 2>&- || true
    ls -la "${{OUTPUT_DIR}}"
}}
trap cleanup EXIT
set -e
mkdir -p "$TEMP_DIR"
{sanitize_call}

_CC_TIMEOUT={claude_timeout_seconds}
timeout $_CC_TIMEOUT bash -c '
PROMPT=$(cat "${{OUTPUT_DIR}}/prompt.txt" 2>&- || echo "")
export HOME="$PWD/.active-swe-home"
mkdir -p "$HOME"
export IS_SANDBOX=1

cp "${{OUTPUT_DIR}}/predict_patch.diff" "$TEMP_DIR/predict_patch.diff" 2>&- || true
cp "${{OUTPUT_DIR}}/test_patch.diff" "$TEMP_DIR/test_patch.diff" 2>&- || true

date -u +"%Y-%m-%dT%H:%M:%SZ" > "${{OUTPUT_DIR}}/.cc_running"

export CLAUDE_CODE_FORCE_NON_STREAMING=1
export CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK=0
export MAX_THINKING_TOKENS={thinking_tokens}
export CLAUDE_CODE_MAX_RETRIES=20

CLAUDE_ARGS=(--print --dangerously-skip-permissions --output-format stream-json --verbose --max-turns {max_turns})
_START_JITTER=$((RANDOM % 15 + 1))
echo "Startup jitter: sleeping $_START_JITTER s..."
sleep $_START_JITTER
CLAUDE_BIN="{CONTAINER_TOOLS_DIR}/claude"
if [[ ! -x "$CLAUDE_BIN" ]]; then CLAUDE_BIN="{CONTAINER_TOOLS_DIR}/claude.exe"; fi
if [[ ! -x "$CLAUDE_BIN" ]]; then echo "Claude Code binary was not found in the mounted tools directory" >&2; exit 127; fi
printf '%s' "$PROMPT" | "$CLAUDE_BIN" "${{CLAUDE_ARGS[@]}}" > "${{OUTPUT_DIR}}"/claude.log 2>"${{OUTPUT_DIR}}"/claude_stderr.log
_CC_EXIT_CODE=$?
if [ "${{_CC_EXIT_CODE}}" -ne 0 ]; then
    echo "CC exited with code ${{_CC_EXIT_CODE}}"
fi
'
TASK_EXIT_CODE=$?
[ $TASK_EXIT_CODE -eq 124 ] && echo "Task timed out after ${{_CC_TIMEOUT}} seconds"
exit $TASK_EXIT_CODE
'''

    with model_env_file(api_key, base_url, model) as env_file:
        exit_code, stdout, stderr = docker_run(
            image=image_name,
            command=runner_script,
            volumes=volumes,
            workdir=".",
            env={
                "INSTANCE_ID": instance_id,
                "OUTPUT_DIR": CONTAINER_OUTPUT_DIR,
                "TEMP_DIR": CONTAINER_TEMP_DIR,
                "IS_SANDBOX": "1",
            },
            env_file=env_file,
            timeout=7500,
            memory="16g",
            network=network,
        )

    # Read eval_result.json
    eval_json_str = ""
    eval_path = os.path.join(output_dir, "eval_result.json")
    if os.path.exists(eval_path):
        with open(eval_path) as f:
            eval_json_str = f.read()

    success = os.path.exists(eval_path)
    return success, eval_json_str


def parse_eval_json(eval_json_str: str) -> dict | None:
    """Parse eval_result.json, handling markdown blocks and Python dict format."""
    if not eval_json_str.strip():
        return None
    json_str = eval_json_str.strip()
    m = re.search(r'```(?:json)?\s*\n?(.*?)```', json_str, re.DOTALL)
    if m:
        json_str = m.group(1).strip()
    try:
        return json.loads(json_str)
    except json.JSONDecodeError:
        try:
            result = ast.literal_eval(json_str)
            if isinstance(result, dict):
                return result
        except (ValueError, SyntaxError):
            return None
    return None


# =============================================================================
# Main
# =============================================================================
def main() -> int:
    parser = argparse.ArgumentParser(description="Active-SWE Judge runner")
    parser.add_argument("--input", "-i", required=True, help="Potential result JSONL (predict_patch + test_patch)")
    parser.add_argument("--input-data", "-d", required=True, help="Downloaded Active-SWE instance JSONL (image, base_commit, and evaluation fields)")
    parser.add_argument("--output", "-o", required=True, help="Output JSONL")
    parser.add_argument("--workdir", default="./workdir_judge", help="Local work dir")
    parser.add_argument("--concurrency", "-c", type=int, default=4, help="Max concurrent containers")
    parser.add_argument("--max-turns", type=int, default=300, help="Maximum Claude Code turns per task (default: 300)")
    parser.add_argument("--claude-timeout-seconds", type=int, default=5400,
                        help="Maximum Claude Code wall time per task in seconds (default: 5400 / 90 min)")
    parser.add_argument("--limit", "-l", type=int, default=0)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--model", default="claude-sonnet-4-6")
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL", ""), help="LLM API base URL (or BASE_URL environment variable)")
    parser.add_argument("--tools-dir", default=os.environ.get("TOOLS_DIR", ""), help="Local dir containing the claude binary (or TOOLS_DIR environment variable)")
    parser.add_argument("--pull", action="store_true", help="Pull images before running")
    parser.add_argument("--allow-network", action="store_true",
                        help="Allow Judge to use its existing host-network mode.")
    args = parser.parse_args()
    if args.max_turns < 1 or args.claude_timeout_seconds < 1:
        parser.error("--max-turns and --claude-timeout-seconds must be positive")
    args.api_key = os.environ.get("API_KEY", "")
    if not args.api_key:
        parser.error("API_KEY environment variable is required for Judge evaluation")
    docker_network = "host" if args.allow_network else "none"
    # Judge deliberately uses the image worktree as-is and
    # does not receive generation-stage Git restrictions or sanitization.
    sanitize_git = False

    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft < 65536:
            resource.setrlimit(resource.RLIMIT_NOFILE, (min(hard, 65536), hard))
    except Exception:
        pass

    try:
        subprocess.run(["docker", "--version"], capture_output=True, check=True)
    except Exception:
        print("ERROR: Docker not installed"); return 1

    # Load Potential result (predict_patch + test_patch + FAIL_TO_PASS).
    print("Loading Potential results...")
    result_map = {}
    with open(args.input) as f:
        for line in f:
            if not line.strip():
                continue
            rec = json.loads(line)
            key = instance_key(rec)
            if key:
                result_map[key] = rec
    print(f"Loaded {len(result_map)} Potential results")

    # Load the downloaded instance data (image, base_commit, and evaluation fields).
    print("Loading instance data...")
    input_data = []
    with open(args.input_data) as f:
        for line in f:
            if not line.strip():
                continue
            input_data.append(json.loads(line))
    print(f"Loaded {len(input_data)} instance records")
    duplicate_iids = {iid for iid, count in Counter(rec.get("instance_id", "") for rec in input_data).items() if iid and count > 1}

    # Merge on (set, instance_id). Public instance_id may repeat across
    # simple/hard, so internal joins use set-qualified keys.
    tasks = []
    for rec in input_data:
        key = instance_key(rec)
        legacy_iid = rec.get("instance_id", "")
        if key in result_map:
            tp_rec = result_map[key]
        elif legacy_iid in result_map and legacy_iid not in duplicate_iids:
            tp_rec = result_map[legacy_iid]
        else:
            continue
        predict_patch = tp_rec.get("predict_patch", "") or tp_rec.get("model_patch", "") or tp_rec.get("patch", "")
        test_patch = tp_rec.get("test_patch", "")
        f2p_tests = tp_rec.get("FAIL_TO_PASS", [])
        rec["predict_patch"] = predict_patch
        rec["test_patch"] = test_patch
        rec["f2p_tests"] = f2p_tests
        tasks.append(rec)
    print(f"Inner join: {len(tasks)} instances kept (N-in-N-out; empty patches handled as placeholders in process_one)")

    if args.limit:
        tasks = tasks[:args.limit]
    if args.resume and os.path.exists(args.output):
        done = set()
        with open(args.output) as f:
            for line in f:
                if line.strip():
                    try:
                        done_rec = json.loads(line)
                        done.add(instance_key(done_rec))
                        if not done_rec.get("set") and done_rec.get("instance_id", "") not in duplicate_iids:
                            done.add(done_rec.get("instance_id", ""))
                    except: pass
        tasks = [t for t in tasks if instance_key(t) not in done and t.get("instance_id") not in done]
        print(f"Resume: {len(tasks)} remaining")

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    total = len(tasks)

    def process_one(task_data: dict) -> dict:
        iid = task_data["instance_id"]
        image_name = task_data.get("image", "")
        base_commit = task_data.get("base_commit", "")
        files_pending_review = task_data.get("files_pending_review", [])
        predict_patch = task_data.get("predict_patch", "")
        test_patch = task_data.get("test_patch", "")
        f2p_tests = task_data.get("f2p_tests", [])

        if not image_name:
            result = _make_empty_result(iid, "no_image")
            result["set"] = task_data.get("set", "")
            return result

        # Conservation placeholder: upstream Recorded/Potential produced no patch or no
        # test_patch → skip container eval, emit empty result so output count
        # matches input count (N-in-N-out).
        if not predict_patch or not predict_patch.strip():
            result = _make_empty_result(iid, "no_predict_patch")
            result["set"] = task_data.get("set", "")
            return result
        if not test_patch or not test_patch.strip():
            result = _make_empty_result(iid, "no_test_patch")
            result["set"] = task_data.get("set", "")
            return result

        work_dir = os.path.join(args.workdir, path_key(task_data))
        os.makedirs(work_dir, exist_ok=True)

        # Render prompt
        rendered_prompt = PROMPT.render(
            files_pending_review=files_pending_review,
            predict_patch=predict_patch,
            test_patch=test_patch,
            f2p_tests="\n".join(f"{i+1}. {t}" for i, t in enumerate(f2p_tests)),
        )

        # Run Judge container.
        ok, eval_json_str = run_judge_container(
            instance_id=iid,
            image_name=image_name,
            base_commit=base_commit,
            output_dir=work_dir,
            prompt_text=rendered_prompt,
            predict_patch=predict_patch,
            test_patch=test_patch,
            api_key=args.api_key,
            base_url=args.base_url,
            model=args.model,
            thinking_tokens=get_thinking_tokens(args.model),
            max_turns=args.max_turns,
            claude_timeout_seconds=args.claude_timeout_seconds,
            tools_dir=args.tools_dir,
            network=docker_network,
            sanitize_git=sanitize_git,
        )

        # Parse eval_result.json
        result = parse_eval_json(eval_json_str)
        if result is None:
            result = _make_empty_result(iid, "no_eval_result")
            result["set"] = task_data.get("set", "")
            return result

        # Validate schema
        if "bugs" not in result:
            result = _make_empty_result(iid, "schema_error: missing bugs")
            result["set"] = task_data.get("set", "")
            return result

        # Post-process
        result = _postprocess_eval_result(result, iid, f2p_tests=f2p_tests)
        result["set"] = task_data.get("set", "")
        return result

    start_time = time.time()
    ok_count, fail_count = 0, 0
    _lock = Lock()

    print(f"Processing {total} instances (concurrency={args.concurrency})...")
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = {pool.submit(process_one, t): t for t in tasks}
        for fut in as_completed(futures):
            iid = futures[fut].get("instance_id", "")
            try:
                record = fut.result()
                with _lock:
                    with open(args.output, 'a', encoding='utf-8') as f:
                        f.write(json.dumps(record, ensure_ascii=False) + '\n')
                    if record.get("eval_error"):
                        fail_count += 1
                    else:
                        ok_count += 1
                err = record.get("eval_error")
                print(f"[{'OK' if not err else 'FAIL'}] {iid}: revealed={int(bool(record.get('all_effective_bugs_validated_by_f2p')))}"
                      + (f" ({err})" if err else ""))
            except Exception as e:
                with _lock: fail_count += 1
                print(f"[ERROR] {iid}: {e}")

    elapsed = time.time() - start_time
    print(f"\n{'='*50}")
    print(f"Done: {ok_count} ok, {fail_count} fail / {total} total ({elapsed:.0f}s)")
    print("Output JSONL written")
    print(f"{'='*50}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Interrupted by user")
        sys.exit(1)

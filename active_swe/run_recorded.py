"""
Recorded Bug Evaluation Runner

Generate a code patch from files pending review, then evaluate it against the
recorded bug tests in a local Docker image.

Usage:
  # Eval-only mode: evaluate an existing predict_patch.
  python -m active_swe.run_recorded --input input.jsonl --output result.jsonl --eval

  # Generation mode: use an LLM to generate a patch.
  python -m active_swe.run_recorded --input input.jsonl --output result.jsonl --model MODEL

Prerequisites:
  - A running Docker Engine
  - Task images available locally, or use --pull
  - Claude Code CLI for generation mode
"""

import argparse
import copy
import json
import os
import re
import resource
import socket
import subprocess
import sys
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Lock

from .harness import (
    evaluate_patch_against_gt, evaluate_patch_against_gt_parsed,
    parse_and_prepare_after_only, eval_with_retry_bash,
    get_thinking_tokens, REINIT_ENV_BASH, SANITIZE_GIT_BASH,
)
from .harness.prompts_paper_aligned import PATCH_GEN_PROMPT as PROMPT
from .api_tunnel import (
    ApiTunnelConfig,
    TUNNEL_BRIDGE,
    TUNNEL_SOCKET,
    resolve_api_tunnel,
    select_api_tunnel_bridge,
)
from .claude_tools import resolve_tools_dir
from .container_paths import (
    OUTPUT_DIR as CONTAINER_OUTPUT_DIR,
    TEMP_DIR as CONTAINER_TEMP_DIR,
    TOOLS_DIR as CONTAINER_TOOLS_DIR,
    image_workdir,
    resolve_mount_target,
)
from .git_policy import disallowed_tools
from .model_env import model_env_file


def instance_key(rec: dict) -> str:
    iid = rec.get("instance_id", "")
    split = rec.get("set", "")
    return f"{split}:{iid}" if split else iid


def path_key(rec: dict) -> str:
    key = instance_key(rec)
    return re.sub(r"[^A-Za-z0-9_.-]+", "__", key).strip("._-") or "unknown"


# =============================================================================
# Docker helpers
# =============================================================================
def docker_run(image: str, command: str, volumes: dict = None,
               workdir: str = ".", env: dict = None,
               env_file: str = "",
               timeout: int = 7200, remove: bool = True,
               memory: str = "8g", cpus: str = "4",
               network: str = "none",
               extra_hosts: list[str] | None = None) -> tuple[int, str, str]:
    """Run a Docker container and return (exit_code, stdout, stderr).

    volumes: {host_path: container_path, ...}. A container path may end in
             ``:ro`` to make that bind mount read-only.
    Relative workdir and mount targets are resolved from image metadata only at
    runtime. Network defaults to ``none`` for isolated evaluation.
    """
    cmd = ["docker", "run"]

    if remove:
        cmd.append("--rm")

    if network:
        cmd.extend(["--network", network])
    for host_mapping in extra_hosts or []:
        cmd.extend(["--add-host", host_mapping])

    cmd.extend(["--memory", memory])
    cmd.extend(["--cpus", cpus])

    configured_workdir = image_workdir(image)
    if workdir:
        selected_workdir = (
            configured_workdir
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

    cmd.append(image)
    cmd.extend(["bash", "-c", command])

    try:
        result = subprocess.run(
            cmd, capture_output=True, timeout=timeout, text=True,
        )
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "TIMEOUT"
    except Exception as exc:
        return -1, "", type(exc).__name__


def docker_pull(image: str) -> bool:
    """Pull an image. Returns True on success."""
    try:
        result = subprocess.run(
            ["docker", "pull", image],
            capture_output=True, timeout=600, text=True,
        )
        return result.returncode == 0
    except Exception:
        return False


# =============================================================================
# Eval container (apply patch + run eval_script)
# =============================================================================
def run_eval_container(
    instance_id: str,
    image_name: str,
    base_commit: str,
    output_dir: str,  # local host dir
    eval_script: str = "",
    solution_patch: str = "",
    network: str = "none",
    sanitize_git: bool = True,
) -> tuple[bool, str]:
    """Run eval in Docker: apply solution.patch + run eval_script.

    Returns (success, after_log_content).
    """
    # Write files to the host output directory mounted by the container helper.
    os.makedirs(output_dir, exist_ok=True)

    if solution_patch:
        with open(os.path.join(output_dir, "solution.patch"), "w") as f:
            f.write(solution_patch)
    if eval_script:
        with open(os.path.join(output_dir, "eval_script.sh"), "w") as f:
            f.write(eval_script)

    sanitize_call = "_sanitize_git_repo\n" if sanitize_git else ""
    runner_script = f'''set -exo pipefail
OUTPUT_DIR="{CONTAINER_OUTPUT_DIR}"
TEMP_DIR="{CONTAINER_TEMP_DIR}"
BASE_COMMIT="{base_commit}"

{eval_with_retry_bash()}
{SANITIZE_GIT_BASH}
{REINIT_ENV_BASH}

mkdir -p "$TEMP_DIR"
mv "${{OUTPUT_DIR}}/eval_script.sh" "$TEMP_DIR/eval_script.sh" 2>&- || true

{sanitize_call}

if [ -s "${{OUTPUT_DIR}}/solution.patch" ]; then
    _patch_applied=false
    _patch_log="${{OUTPUT_DIR}}/code_patch_apply.log"
    : > "$_patch_log"
    if git apply --whitespace=fix "${{OUTPUT_DIR}}/solution.patch" >>"$_patch_log" 2>&1; then _patch_applied=true; fi
    if [ "$_patch_applied" = "false" ] && git apply -p1 -v "${{OUTPUT_DIR}}/solution.patch" >>"$_patch_log" 2>&1; then _patch_applied=true; fi
    if [ "$_patch_applied" = "false" ] && patch --batch --fuzz=5 -p1 -i "${{OUTPUT_DIR}}/solution.patch" >>"$_patch_log" 2>&1; then _patch_applied=true; fi
    if [ "$_patch_applied" = "false" ]; then
        echo "CODE_PATCH_APPLY_FAILED" >> "$_patch_log"
        cp "$_patch_log" "${{OUTPUT_DIR}}/patch_apply_failed.log"
        exit 42
    fi
fi

_reinit_env
_eval_with_retry "${{OUTPUT_DIR}}/after.log"

touch "${{OUTPUT_DIR}}/.eval_done"
ls -la "${{OUTPUT_DIR}}"
'''

    exit_code, stdout, stderr = docker_run(
        image=image_name,
        command=runner_script,
        volumes={output_dir: CONTAINER_OUTPUT_DIR},
        workdir=".",
        env={"INSTANCE_ID": instance_id, "OUTPUT_DIR": CONTAINER_OUTPUT_DIR},
        timeout=7200,
        memory="8g",
        network=network,
    )

    # Read after.log
    after_log_path = os.path.join(output_dir, "after.log")
    after_log = ""
    if os.path.exists(after_log_path):
        with open(after_log_path) as f:
            after_log = f.read()

    success = exit_code == 0 or os.path.exists(os.path.join(output_dir, ".eval_done"))
    return success, after_log


# =============================================================================
# Gen container (LLM generates patch via Claude Code)
# =============================================================================
def run_gen_container(
    instance_id: str,
    image_name: str,
    base_commit: str,
    output_dir: str,
    prompt_text: str,
    api_key: str = "",
    base_url: str = "",
    model: str = "claude-sonnet-4-6",
    thinking_tokens: int = 63000,
    max_turns: int = 300,
    claude_timeout_seconds: int = 5400,
    tools_dir: str = "",  # local dir with the claude binary
    network: str = "none",
    sanitize_git: bool = True,
    api_tunnel: ApiTunnelConfig | None = None,
) -> tuple[bool, str]:
    """Run gen in Docker: Claude Code generates solution.patch.

    Returns (success, solution_patch_content).

    Claude Code uses the user-provided Anthropic-compatible endpoint directly.
    """
    os.makedirs(output_dir, exist_ok=True)
    if api_tunnel:
        api_tunnel = select_api_tunnel_bridge(api_tunnel, image_name)

    # Write prompt to output dir
    with open(os.path.join(output_dir, "prompt.txt"), "w") as f:
        f.write(prompt_text)

    # Write disallow args
    disallow_content = disallowed_tools()
    with open(os.path.join(output_dir, "disallow_args.txt"), "w") as f:
        f.write(disallow_content)

    # Claude Code is executable input, never mutable task state.
    volumes = {output_dir: CONTAINER_OUTPUT_DIR}
    tools_dir = resolve_tools_dir(tools_dir)
    if tools_dir and os.path.isdir(tools_dir):
        volumes[tools_dir] = f"{CONTAINER_TOOLS_DIR}:ro"
    if api_tunnel:
        volumes[api_tunnel.socket_path] = f"{TUNNEL_SOCKET}:ro"
        volumes[api_tunnel.bridge_path] = f"{TUNNEL_BRIDGE}:ro"

    sanitize_call = "_sanitize_git_repo\n" if sanitize_git else ""
    tunnel_start = ""
    if api_tunnel:
        tunnel_start = f'''
{TUNNEL_BRIDGE} --socket {TUNNEL_SOCKET} --listen-port {api_tunnel.api_port} &
_API_TUNNEL_BRIDGE_PID=$!
sleep 0.2
if ! kill -0 "$_API_TUNNEL_BRIDGE_PID" 2>&-; then
    echo "ERROR: model API tunnel bridge failed to start" >&2
    wait "$_API_TUNNEL_BRIDGE_PID" || true
    exit 125
fi
'''
    runner_script = f'''set -uo pipefail
OUTPUT_DIR="{CONTAINER_OUTPUT_DIR}"
TEMP_DIR="{CONTAINER_TEMP_DIR}"
BASE_COMMIT="{base_commit}"
{SANITIZE_GIT_BASH}

cleanup() {{
    if [ -n "${{_API_TUNNEL_BRIDGE_PID:-}}" ]; then
        kill "$_API_TUNNEL_BRIDGE_PID" 2>&- || true
        wait "$_API_TUNNEL_BRIDGE_PID" 2>&- || true
    fi
    if [ -f "$TEMP_DIR/solution.patch" ]; then
        cp "$TEMP_DIR/solution.patch" "${{OUTPUT_DIR}}/solution.patch"
        echo "Copied solution.patch"
    else
        echo "WARNING: solution.patch was not generated"
    fi
    touch "${{OUTPUT_DIR}}/.gen_done"
    find "${{OUTPUT_DIR}}" -type f ! -name "solution.patch" ! -name "claude.log" ! -name "trajectories.jsonl" ! -name "claude_stderr.log" ! -name ".gen_done" -delete 2>&- || true
    ls -la "${{OUTPUT_DIR}}"
}}
trap cleanup EXIT
set -e
mkdir -p "$TEMP_DIR"
{tunnel_start}
{sanitize_call}

_CC_TIMEOUT={claude_timeout_seconds}
timeout $_CC_TIMEOUT bash -c '
mv "${{OUTPUT_DIR}}/eval_script.sh" "$TEMP_DIR/eval_script.sh" 2>&- || true
PROMPT=$(cat "${{OUTPUT_DIR}}/prompt.txt" 2>&- || echo "")
export HOME="$PWD/.active-swe-home"
mkdir -p "$HOME"
export IS_SANDBOX=1

date -u +"%Y-%m-%dT%H:%M:%SZ" > "${{OUTPUT_DIR}}/.cc_running"

export CLAUDE_CODE_FORCE_NON_STREAMING=1
export CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK=0
export MAX_THINKING_TOKENS={thinking_tokens}
export CLAUDE_CODE_MAX_RETRIES=20

CLAUDE_ARGS=(--print --dangerously-skip-permissions --output-format stream-json --verbose --max-turns {max_turns})
if [ -s "${{OUTPUT_DIR}}/disallow_args.txt" ]; then
    _disallow_val=$(cat "${{OUTPUT_DIR}}/disallow_args.txt")
    if [ -n "$_disallow_val" ]; then
        CLAUDE_ARGS+=(--disallowedTools "$_disallow_val")
    fi
fi
_START_JITTER=$((RANDOM % 15 + 1))
echo "Startup jitter: sleeping $_START_JITTER s..."
sleep $_START_JITTER
CLAUDE_BIN="{CONTAINER_TOOLS_DIR}/claude"
if [[ ! -x "$CLAUDE_BIN" ]]; then CLAUDE_BIN="{CONTAINER_TOOLS_DIR}/claude.exe"; fi
if [[ ! -x "$CLAUDE_BIN" ]]; then echo "Claude Code binary was not found in the mounted tools directory" >&2; exit 127; fi
printf '%s' "$PROMPT" | "$CLAUDE_BIN" "${{CLAUDE_ARGS[@]}}" > "${{OUTPUT_DIR}}"/claude.log 2>"${{OUTPUT_DIR}}"/claude_stderr.log
'
TASK_EXIT_CODE=$?
[ $TASK_EXIT_CODE -eq 124 ] && echo "Task timed out ($_CC_TIMEOUT seconds)"
exit $TASK_EXIT_CODE
'''

    # Routing names are not credentials and may be needed by compatible APIs.
    _cc_env = {
        "INSTANCE_ID": instance_id,
        "OUTPUT_DIR": CONTAINER_OUTPUT_DIR,
        "TEMP_DIR": CONTAINER_TEMP_DIR,
        "IS_SANDBOX": "1",
        "ANTHROPIC_MODEL": model,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model,
    }
    extra_hosts: list[str] = []
    if api_tunnel:
        loopback = socket.gethostbyname("localhost")
        extra_hosts.append(f"{api_tunnel.api_hostname}:{loopback}")

    with model_env_file(api_key, base_url, model) as env_file:
        exit_code, stdout, stderr = docker_run(
            image=image_name,
            command=runner_script,
            volumes=volumes,
            workdir=".",
            env=_cc_env,
            env_file=env_file,
            timeout=7500,
            memory="16g",
            network=network,
            extra_hosts=extra_hosts,
        )

    # Read solution.patch
    patch_path = os.path.join(output_dir, "solution.patch")
    patch_content = ""
    if os.path.exists(patch_path):
        with open(patch_path) as f:
            patch_content = f.read()

    success = exit_code == 0 or os.path.exists(os.path.join(output_dir, ".gen_done"))
    if not patch_content:
        diagnostic_path = os.path.join(output_dir, "runner_result.log")
        with open(diagnostic_path, "w", encoding="utf-8", errors="replace") as stream:
            stream.write(f"exit_code={exit_code}\n")
            stream.write(f"stdout_present={bool(stdout)}\n")
            stream.write(f"stderr_present={bool(stderr)}\n")
    return success, patch_content


# =============================================================================
# Hunk-level metrics
# =============================================================================
def parse_pred_edits(diff_text: str):
    edits = []
    current_file = None
    current_hunk = None
    old_line = None
    for line in diff_text.split('\n'):
        if line.startswith('+++ '):
            path = line[4:].strip()
            current_file = path[2:] if path.startswith('b/') else None
        elif line.startswith('--- '):
            pass
        elif line.startswith('@@') and current_file is not None:
            if current_hunk is not None:
                edits.append(current_hunk)
            m = re.match(r'@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@', line)
            if m:
                old_line = int(m.group(1))
                current_hunk = {'file': current_file, 'old_start': old_line,
                                'removed_line_numbers': [], 'added_lines': [],
                                'insertion_anchor': None}
            else:
                current_hunk = None
        elif current_hunk is not None:
            if line.startswith('-') and not line.startswith('---'):
                current_hunk['removed_line_numbers'].append(old_line)
                old_line += 1
            elif line.startswith('+') and not line.startswith('+++'):
                if current_hunk['insertion_anchor'] is None and not current_hunk['removed_line_numbers']:
                    current_hunk['insertion_anchor'] = old_line
                current_hunk['added_lines'].append(line[1:].rstrip())
            elif line.startswith(' '):
                old_line += 1
    if current_hunk is not None:
        edits.append(current_hunk)
    return edits


def compute_hunk_metrics(gt_hunks, pred_edits, tau: int = 3):
    n_gt = len(gt_hunks)
    n_pred = len(pred_edits)
    gt_hit = set()
    pred_valid = set()
    for gi, g in enumerate(gt_hunks):
        for pi, p in enumerate(pred_edits):
            # Simple match: same file, overlapping line ranges
            if g['file'] == p['file']:
                gt_lines = g.get('removed_line_numbers', [])
                pred_lines = p.get('removed_line_numbers', [])
                if gt_lines and pred_lines:
                    if any(abs(g2 - p2) <= tau for g2 in gt_lines for p2 in pred_lines):
                        gt_hit.add(gi)
                        pred_valid.add(pi)
                elif not gt_lines and not pred_lines:
                    if abs(g.get('old_start', 0) - p.get('old_start', 0)) <= tau:
                        gt_hit.add(gi)
                        pred_valid.add(pi)

    hunk_recall = len(gt_hit) / n_gt if n_gt > 0 else 0
    hunk_precision = len(pred_valid) / n_pred if n_pred > 0 else 0
    return {
        'hunk_recall': hunk_recall, 'hunk_precision': hunk_precision,
    }


# =============================================================================
# Main
# =============================================================================
def main() -> int:
    parser = argparse.ArgumentParser(description="Active-SWE Recorded Bug Evaluation runner")
    parser.add_argument("--input", "-i", required=True, help="Input JSONL path")
    parser.add_argument("--output", "-o", required=True, help="Output JSONL path")
    parser.add_argument("--workdir", default="./workdir", help="Local work dir for container outputs")
    parser.add_argument("--concurrency", "-c", type=int, default=4, help="Max concurrent docker containers")
    parser.add_argument("--max-turns", type=int, default=300, help="Maximum Claude Code turns per task (default: 300)")
    parser.add_argument("--claude-timeout-seconds", type=int, default=5400,
                        help="Maximum Claude Code wall time per task in seconds (default: 5400 / 90 min)")
    parser.add_argument("--limit", "-l", type=int, default=0, help="Limit number of tasks")
    parser.add_argument("--resume", action="store_true", help="Skip already completed instances")
    parser.add_argument("--model", default="claude-sonnet-4-6", help="LLM model name")
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL", ""), help="LLM API base URL (or BASE_URL environment variable)")
    parser.add_argument("--tools-dir", default=os.environ.get("TOOLS_DIR", ""), help="Local dir containing the claude binary (or TOOLS_DIR environment variable)")
    parser.add_argument("--eval", action="store_true", help="Eval mode: use existing predict_patch (no LLM)")
    parser.add_argument("--eval-input", default="", help="Path to existing patch result JSONL for --eval mode")
    parser.add_argument("--tau", type=int, default=3, help="Line tolerance for hunk matching")
    parser.add_argument("--pull", action="store_true", help="Pull images before running")
    parser.add_argument("--allow-network", action="store_true",
                        help="Use unrestricted host networking for local debugging only.")
    parser.add_argument(
        "--api-tunnel-socket",
        default=os.environ.get("ACTIVE_SWE_API_TUNNEL_SOCKET", ""),
        help="Unix socket for fixed-destination Recorded model API access.",
    )
    parser.add_argument(
        "--api-tunnel-bridge",
        default=os.environ.get("ACTIVE_SWE_API_TUNNEL_BRIDGE", ""),
        help="Executable bridge used with --api-tunnel-socket.",
    )
    parser.add_argument("--keep-original-git", action="store_true",
                        help="Disable runtime Git sanitization. The default replaces repository history with one clean commit.")

    args = parser.parse_args()
    if args.max_turns < 1 or args.claude_timeout_seconds < 1:
        parser.error("--max-turns and --claude-timeout-seconds must be positive")
    args.api_key = os.environ.get("API_KEY", "")
    if not args.eval and not args.api_key:
        parser.error("API_KEY environment variable is required for generation")
    try:
        api_tunnel = resolve_api_tunnel(
            args.base_url, args.api_tunnel_socket, args.api_tunnel_bridge
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.allow_network and api_tunnel:
        parser.error("--allow-network and --api-tunnel-socket are mutually exclusive")
    if not args.eval and not args.allow_network and not api_tunnel:
        parser.error(
            "Recorded generation requires a configured API tunnel; "
            "--allow-network is only for local debugging"
        )
    gen_network = "host" if args.allow_network else "none"
    # The oracle evaluator must never inherit generation networking.
    eval_network = "none"
    sanitize_git = not args.keep_original_git

    # Raise fd limit
    try:
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        target = min(hard, 65536)
        if soft < target:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
    except Exception:
        pass

    # Check Docker
    try:
        subprocess.run(["docker", "--version"], capture_output=True, check=True)
    except Exception:
        print("ERROR: Docker not found. Please install Docker first.")
        return 1

    # Load tasks
    print("Loading input tasks...")
    tasks = []
    with open(args.input, 'r', encoding='utf-8') as f:
        for line in f:
            if line.strip():
                tasks.append(json.loads(line))
    print(f"Loaded {len(tasks)} tasks")
    duplicate_iids = {iid for iid, count in Counter(t.get("instance_id", "") for t in tasks).items() if iid and count > 1}

    # Eval mode: merge predict_patch — CONSERVATION: keep ALL input tasks.
    # Tasks without a predict_patch (not in eval_map, or empty patch) are
    # retained; process_one will emit a no_predict_patch fail record for them
    # so stage output count == input count (N-in-N-out).
    if args.eval:
        eval_map = {}
        with open(args.eval_input, 'r', encoding='utf-8') as f:
            for line in f:
                if line.strip():
                    rec = json.loads(line)
                    key = instance_key(rec)
                    patch = rec.get("predict_patch", "") or rec.get("model_patch", "") or rec.get("patch", "")
                    if key and patch and patch.strip():
                        eval_map[key] = patch
        no_patch = 0
        for task in tasks:
            key = instance_key(task)
            legacy_iid = task["instance_id"]
            if key in eval_map:
                task["_eval_patch"] = eval_map[key]
            elif legacy_iid in eval_map and legacy_iid not in duplicate_iids:
                task["_eval_patch"] = eval_map[legacy_iid]
            else:
                task["_eval_patch"] = ""  # empty → process_one emits placeholder
                no_patch += 1
        print(f"Eval mode: {len(tasks)} tasks kept ({len(eval_map)} with predict_patch, "
              f"{no_patch} without → will emit placeholders)")

    if args.limit:
        tasks = tasks[:args.limit]
        print(f"Limited to {len(tasks)} tasks")

    # Resume
    done_ids = set()
    if args.resume and os.path.exists(args.output):
        with open(args.output, 'r', encoding='utf-8') as f:
            for line in f:
                if line.strip():
                    try:
                        done_rec = json.loads(line)
                        done_ids.add(instance_key(done_rec))
                        if not done_rec.get("set") and done_rec.get("instance_id", "") not in duplicate_iids:
                            done_ids.add(done_rec.get("instance_id", ""))
                    except (json.JSONDecodeError, KeyError):
                        pass
        if done_ids:
            before = len(tasks)
            tasks = [t for t in tasks if instance_key(t) not in done_ids and t["instance_id"] not in done_ids]
            print(f"Resume: skipping {len(done_ids)} done, {before} -> {len(tasks)} remaining")

    # Create output dir
    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)

    total = len(tasks)
    _no_llm = args.eval

    # Pull images if needed
    if args.pull:
        images = set(t.get("image", "") for t in tasks)
        print(f"Pulling {len(images)} images...")
        for img in sorted(images):
            print(f"  Pulling {img}...")
            if not docker_pull(img):
                print(f"  [WARN] Failed to pull {img}")

    # State
    success_count = 0
    fail_count = 0
    _stats_lock = Lock()

    def process_one(instance_id: str, task_data: dict) -> dict:
        """Process a single instance: gen and/or eval."""
        image_name = task_data.get("image", "")
        base_commit = task_data.get("base_commit", "")
        files_pending_review = task_data.get("files_pending_review", [])
        eval_script = task_data.get("eval_script", "")

        if not image_name:
            return make_fail_record(instance_id, task_data, "no_image")

        work_dir = os.path.join(args.workdir, path_key(task_data))
        os.makedirs(work_dir, exist_ok=True)

        predict_patch = ""

        if _no_llm:
            # Eval mode: the submitted patch is provided by --eval-input.
            predict_patch = task_data.get("_eval_patch", "")
            if not predict_patch:
                return make_fail_record(instance_id, task_data, "no_patch")
        else:
            # Gen mode: LLM generates patch
            rendered_prompt = PROMPT.render(files_pending_review=files_pending_review)
            gen_ok, patch_content = run_gen_container(
                instance_id=instance_id,
                image_name=image_name,
                base_commit=base_commit,
                output_dir=os.path.join(work_dir, "gen"),
                prompt_text=rendered_prompt,
                api_key=args.api_key,
                base_url=args.base_url,
                model=args.model,
                thinking_tokens=get_thinking_tokens(args.model),
                max_turns=args.max_turns,
                claude_timeout_seconds=args.claude_timeout_seconds,
                tools_dir=args.tools_dir,
                network=gen_network,
                sanitize_git=sanitize_git,
                api_tunnel=api_tunnel,
            )
            predict_patch = patch_content
            if not predict_patch:
                return make_fail_record(instance_id, task_data, "no_patch_gen")

        # Run eval
        eval_dir = os.path.join(work_dir, "eval")
        eval_ok, after_log = run_eval_container(
            instance_id=instance_id,
            image_name=image_name,
            base_commit=base_commit,
            output_dir=eval_dir,
            eval_script=eval_script,
            solution_patch=predict_patch,
            network=eval_network,
            sanitize_git=sanitize_git,
        )

        if not eval_ok:
            status = "code_patch_apply_failed" if os.path.exists(
                os.path.join(eval_dir, "patch_apply_failed.log")
            ) else "eval_failed"
            return make_fail_record(instance_id, task_data, status, predict_patch=predict_patch)

        if not predict_patch and not after_log:
            return make_fail_record(instance_id, task_data, "no_output")

        # Parse after.log
        language = task_data.get("language", "")
        test_framework = task_data.get("test_framework", "")
        log_parser = task_data.get("log_parser", "")

        after_real = {}
        if after_log:
            try:
                after_real, _ = parse_and_prepare_after_only(
                    after_log, language=language, test_framework=test_framework, log_parser=log_parser)
            except Exception as e:
                print(f"[PARSE_ERROR] {instance_id}: {e}")

        # Evaluate against GT
        gt_f2p = task_data.get("FAIL_TO_PASS", [])
        gt_p2p = task_data.get("PASS_TO_PASS", [])

        try:
            if after_real:
                eval_result = evaluate_patch_against_gt_parsed(gt_f2p, gt_p2p, after_real)
            else:
                eval_result = evaluate_patch_against_gt(gt_f2p, gt_p2p, after_log,
                                                        language=language, test_framework=test_framework, log_parser=log_parser)
        except Exception as e:
            eval_result = {
                "FAIL_TO_PASS": [], "PASS_TO_PASS": [],
                "f2p_passed": [], "f2p_failed": list(gt_f2p),
                "p2p_passed": [], "p2p_failed": list(gt_p2p),
                "p2p_flaky": [],
            }

        gt_f2p_set = set(gt_f2p)
        gt_p2p_set = set(gt_p2p)
        f2p_passed_set = set(eval_result["f2p_passed"])
        p2p_passed_set = set(eval_result["p2p_passed"])
        # The paper defines Resolved over the complete GT F2P/P2P set.
        strict_resolved = 1 if f2p_passed_set >= gt_f2p_set and p2p_passed_set >= gt_p2p_set else 0

        # Hunk metrics
        edit_hunks = task_data.get('edit_hunks', [])
        hm = {}
        if edit_hunks and predict_patch:
            try:
                pred_edits = parse_pred_edits(predict_patch)
                hm = compute_hunk_metrics(edit_hunks, pred_edits, tau=args.tau)
            except Exception:
                pass

        return {
            "instance_id": instance_id,
            "set": task_data.get("set", ""),
            "repo": task_data.get("repo", ""),
            "status": "success",
            "predict_patch": predict_patch,
            "gt_fail_to_pass": list(gt_f2p),
            "gt_pass_to_pass": list(gt_p2p),
            "FAIL_TO_PASS": eval_result["FAIL_TO_PASS"],
            "PASS_TO_PASS": eval_result["PASS_TO_PASS"],
            "strict_resolved": strict_resolved,
            "hunk_recall": hm.get("hunk_recall", 0),
            "hunk_precision": hm.get("hunk_precision", 0),
        }

    def make_fail_record(instance_id, task_data, status="failed", predict_patch=""):
        return {"instance_id": instance_id, "repo": task_data.get("repo", ""),
                "set": task_data.get("set", ""),
                "status": status, "predict_patch": predict_patch,
                "gt_fail_to_pass": list(task_data.get("FAIL_TO_PASS", [])),
                "gt_pass_to_pass": list(task_data.get("PASS_TO_PASS", [])),
                "FAIL_TO_PASS": [], "PASS_TO_PASS": [],
                "strict_resolved": 0, "hunk_recall": 0, "hunk_precision": 0}

    # Run
    start_time = time.time()
    print(f"Processing {total} instances (concurrency={args.concurrency})...")

    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = {pool.submit(process_one, t["instance_id"], t): t for t in tasks}
        for fut in as_completed(futures):
            iid = futures[fut]["instance_id"]
            try:
                record = fut.result()
                with _stats_lock:
                    with open(args.output, 'a', encoding='utf-8') as f:
                        f.write(json.dumps(record, ensure_ascii=False) + '\n')
                    if record.get("status") == "success":
                        success_count += 1
                    else:
                        fail_count += 1
                resolved = record.get("strict_resolved", 0)
                print(f"[{'OK' if record['status']=='success' else 'FAIL'}] {iid}: resolved={resolved}")
            except Exception as e:
                with _stats_lock:
                    fail_count += 1
                print(f"[ERROR] {iid}: {e}")

    elapsed = time.time() - start_time
    print(f"\n{'='*50}")
    print(f"Done: {success_count} ok, {fail_count} fail / {total} total")
    print(f"Elapsed: {elapsed:.0f}s")
    print("Output JSONL written")
    print(f"{'='*50}")

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("Interrupted by user")
        sys.exit(1)

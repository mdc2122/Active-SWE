"""
Potential Bug Evaluation Runner

Generate a test patch from a Recorded-stage code patch, then validate its
fail-to-pass behavior before and after applying that code patch.

Usage:
  # Eval-only mode: run before/after tests with an existing test_patch.
  python -m active_swe.run_potential --input input.jsonl --result recorded.jsonl --output result.jsonl --eval

  # Generation mode: use an LLM to generate a test_patch.
  python -m active_swe.run_potential --input input.jsonl --result recorded.jsonl --output result.jsonl --model MODEL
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
    eval_with_retry_bash, get_thinking_tokens, REINIT_ENV_BASH, SANITIZE_GIT_BASH,
    parse_and_prepare, classify_all_tests, derive_f2p_p2p_from_maps,
    _get_log_parser,
    render_eval_script, extract_test_functions_from_patch,
    match_expected_funcs, _dedup_status_maps, _dedup_parametrized_tests,
)
from .harness.prompts_paper_aligned import TEST_GEN_PROMPT as PROMPT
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


def docker_run(image: str, command: str, volumes: dict = None,
               workdir: str = ".", env: dict = None,
               env_file: str = "",
               timeout: int = 7200, remove: bool = True,
               memory: str = "16g", cpus: str = "4",
               network: str = "none",
               extra_hosts: list[str] | None = None) -> tuple:
    """Run a container with paths derived from image metadata at runtime."""
    cmd = ["docker", "run"]
    if remove:
        cmd.append("--rm")
    if network:
        cmd.extend(["--network", network])
    for host_mapping in extra_hosts or []:
        cmd.extend(["--add-host", host_mapping])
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


def run_before_container(image_name: str, base_commit: str, output_dir: str,
                         eval_script: str, test_patch: str,
                         network: str = "none", sanitize_git: bool = True) -> str:
    """Run before test: apply test_patch only, run eval_script, return before.log."""
    os.makedirs(output_dir, exist_ok=True)

    with open(os.path.join(output_dir, "eval_script.sh"), "w") as f:
        f.write(eval_script)
    with open(os.path.join(output_dir, "test_solution.patch"), "w") as f:
        f.write(test_patch)

    sanitize_call = "_sanitize_git_repo\n" if sanitize_git else ""
    script = fr'''set -eo pipefail
OUTPUT_DIR="{CONTAINER_OUTPUT_DIR}"
BASE_COMMIT="{base_commit}"
{eval_with_retry_bash()}
{SANITIZE_GIT_BASH}

{sanitize_call}
awk '/^--- / {{ old=$2; next }} /^\+\+\+ b\// && old !~ /^a\// {{ sub(/^\+\+\+ b\//, ""); print }}' "${{OUTPUT_DIR}}/test_solution.patch" 2>&- | while read _f; do rm -f -- "$_f" 2>&-; done || true
_eval_with_retry "${{OUTPUT_DIR}}/before.log"
'''
    docker_run(image=image_name, command=script,
               volumes={output_dir: CONTAINER_OUTPUT_DIR}, workdir=".",
               env={"OUTPUT_DIR": CONTAINER_OUTPUT_DIR, "BASE_COMMIT": base_commit},
               timeout=7200, memory="16g", network=network)

    log_path = os.path.join(output_dir, "before.log")
    return open(log_path).read() if os.path.exists(log_path) else ""


def run_after_container(image_name: str, base_commit: str, output_dir: str,
                        eval_script: str, test_patch: str, code_patch: str,
                        network: str = "none", sanitize_git: bool = True) -> str:
    """Run after test: apply test_patch + code_patch, run eval_script, return after.log."""
    os.makedirs(output_dir, exist_ok=True)

    with open(os.path.join(output_dir, "eval_script.sh"), "w") as f:
        f.write(eval_script)
    with open(os.path.join(output_dir, "test_solution.patch"), "w") as f:
        f.write(test_patch)
    with open(os.path.join(output_dir, "code_patch.diff"), "w") as f:
        f.write(code_patch)

    sanitize_call = "_sanitize_git_repo\n" if sanitize_git else ""
    script = fr'''set -eo pipefail
OUTPUT_DIR="{CONTAINER_OUTPUT_DIR}"
BASE_COMMIT="{base_commit}"
{eval_with_retry_bash()}
{SANITIZE_GIT_BASH}
{REINIT_ENV_BASH}

{sanitize_call}
awk '/^--- / {{ old=$2; next }} /^\+\+\+ b\// && old !~ /^a\// {{ sub(/^\+\+\+ b\//, ""); print }}' "${{OUTPUT_DIR}}/test_solution.patch" 2>&- | while read _f; do rm -f -- "$_f" 2>&-; done || true
if [ -s "${{OUTPUT_DIR}}/code_patch.diff" ]; then
    _patch_applied=false
    _patch_log="${{OUTPUT_DIR}}/code_patch_apply.log"
    : > "$_patch_log"
    if git apply --whitespace=fix "${{OUTPUT_DIR}}/code_patch.diff" >>"$_patch_log" 2>&1; then _patch_applied=true; fi
    if [ "$_patch_applied" = "false" ] && git apply --3way "${{OUTPUT_DIR}}/code_patch.diff" >>"$_patch_log" 2>&1; then _patch_applied=true; fi
    if [ "$_patch_applied" = "false" ] && git apply -p1 --whitespace=fix "${{OUTPUT_DIR}}/code_patch.diff" >>"$_patch_log" 2>&1; then _patch_applied=true; fi
    if [ "$_patch_applied" = "false" ] && patch --batch --fuzz=5 -p1 -i "${{OUTPUT_DIR}}/code_patch.diff" >>"$_patch_log" 2>&1; then _patch_applied=true; fi
    if [ "$_patch_applied" = "false" ]; then
        echo "CODE_PATCH_APPLY_FAILED" >> "$_patch_log"
        cp "$_patch_log" "${{OUTPUT_DIR}}/patch_apply_failed.log"
        exit 42
    fi
fi
_reinit_env
_eval_with_retry "${{OUTPUT_DIR}}/after.log"
'''
    docker_run(image=image_name, command=script,
               volumes={output_dir: CONTAINER_OUTPUT_DIR}, workdir=".",
               env={"OUTPUT_DIR": CONTAINER_OUTPUT_DIR, "BASE_COMMIT": base_commit},
               timeout=7200, memory="16g", network=network)

    log_path = os.path.join(output_dir, "after.log")
    return open(log_path).read() if os.path.exists(log_path) else ""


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
    tools_dir: str = "",
    network: str = "none",
    sanitize_git: bool = True,
    api_tunnel: ApiTunnelConfig | None = None,
) -> tuple[bool, str, str]:
    """Run gen in Docker: Claude Code generates test_solution.patch + test_cmd.txt.

    Returns (success, test_patch_content, test_cmd_content).
    Claude Code uses the user-provided Anthropic-compatible endpoint directly.
    """
    os.makedirs(output_dir, exist_ok=True)
    if api_tunnel:
        api_tunnel = select_api_tunnel_bridge(api_tunnel, image_name)
    with open(os.path.join(output_dir, "prompt.txt"), "w") as f:
        f.write(prompt_text)
    with open(os.path.join(output_dir, "disallow_args.txt"), "w") as f:
        f.write(disallowed_tools())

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
    if [ -f "$TEMP_DIR/test_solution.patch" ]; then
        cp "$TEMP_DIR/test_solution.patch" "${{OUTPUT_DIR}}/test_solution.patch"
        echo "Copied test_solution.patch"
    else
        echo "WARNING: test_solution.patch was not generated"
    fi
    if [ -f "$TEMP_DIR/test_cmd.txt" ]; then
        cp "$TEMP_DIR/test_cmd.txt" "${{OUTPUT_DIR}}/test_cmd.txt"
    fi
    touch "${{OUTPUT_DIR}}/.gen_done"
    find "${{OUTPUT_DIR}}" -type f ! -name "test_solution.patch" ! -name "test_cmd.txt" ! -name "claude.log" ! -name "trajectories.jsonl" ! -name "claude_stderr.log" ! -name ".gen_done" ! -name "prompt.txt" -delete 2>&- || true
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
            extra_hosts=extra_hosts,
        )

    # Read generated test_solution.patch + test_cmd.txt
    test_patch_path = os.path.join(output_dir, "test_solution.patch")
    test_cmd_path = os.path.join(output_dir, "test_cmd.txt")
    test_patch_content = ""
    test_cmd_content = ""
    success = False
    if os.path.exists(test_patch_path):
        with open(test_patch_path) as f:
            test_patch_content = f.read().strip()
        success = bool(test_patch_content)
    if os.path.exists(test_cmd_path):
        with open(test_cmd_path) as f:
            test_cmd_content = f.read().strip()

    if not success:
        print(f"[gen] {instance_id}: claude exited {exit_code}, no test_solution.patch "
              f"(stderr_present={bool(stderr)})")
    else:
        print(f"[gen] {instance_id}: generated test_patch ({len(test_patch_content)} chars), "
              f"test_cmd ({len(test_cmd_content)} chars)")
    return success, test_patch_content, test_cmd_content


def main() -> int:
    parser = argparse.ArgumentParser(description="Active-SWE Potential Bug Evaluation runner")
    parser.add_argument("--input", "-i", required=True, help="Downloaded Active-SWE instance JSONL")
    parser.add_argument("--result", "-r", required=True, help="Recorded result JSONL with predict_patch")
    parser.add_argument("--output", "-o", required=True, help="Output JSONL")
    parser.add_argument("--workdir", default="./workdir_potential", help="Local work dir")
    parser.add_argument("--concurrency", "-c", type=int, default=4)
    parser.add_argument("--max-turns", type=int, default=300, help="Maximum Claude Code turns per task (default: 300)")
    parser.add_argument("--claude-timeout-seconds", type=int, default=5400,
                        help="Maximum Claude Code wall time per task in seconds (default: 5400 / 90 min)")
    parser.add_argument("--limit", "-l", type=int, default=0)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--model", default="claude-sonnet-4-6")
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL", ""))
    parser.add_argument("--tools-dir", default=os.environ.get("TOOLS_DIR", ""))
    parser.add_argument("--eval", action="store_true", help="Eval mode: use existing test_patch")
    parser.add_argument("--eval-input", default="", help="Existing Potential result for --eval mode")
    parser.add_argument("--pull", action="store_true", help="Pull images before running")
    parser.add_argument("--allow-network", action="store_true",
                        help="Use unrestricted host networking for local debugging only.")
    parser.add_argument(
        "--api-tunnel-socket",
        default=os.environ.get("ACTIVE_SWE_API_TUNNEL_SOCKET", ""),
        help="Unix socket for fixed-destination Potential model API access.",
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
            "Potential generation requires a configured API tunnel; "
            "--allow-network is only for local debugging"
        )
    gen_network = "host" if args.allow_network else "none"
    # before/after are official oracle evaluations and always run offline.
    eval_network = "none"
    sanitize_git = not args.keep_original_git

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

    # Load input data
    print("Loading input tasks...")
    tasks = []
    with open(args.input) as f:
        for line in f:
            if line.strip():
                tasks.append(json.loads(line))
    duplicate_iids = {iid for iid, count in Counter(t.get("instance_id", "") for t in tasks).items() if iid and count > 1}

    # Inner join with Recorded results. Keep every input instance: rows without
    # a code patch are retained as placeholders so
    # stage output count == input count (N-in-N-out). process_one will emit a
    # no_predict_patch placeholder record for them.
    result_map = {}
    with open(args.result) as f:
        for line in f:
            if line.strip():
                d = json.loads(line)
                key = instance_key(d)
                if key:
                    result_map[key] = d  # Keep even if Recorded emitted no code patch.
    merged = []
    skipped_no_recorded = 0
    for t in tasks:
        key = instance_key(t)
        legacy_iid = t["instance_id"]
        if key in result_map:
            r = result_map[key]
            pp = r.get("predict_patch", "") or ""
            t["predict_patch"] = pp
            _cp = r.get("code_patch")
            t["code_patch"] = _cp if _cp else pp
            t["_recorded_status"] = r.get("status", "")
            merged.append(t)
        elif legacy_iid in result_map and legacy_iid not in duplicate_iids:
            r = result_map[legacy_iid]
            pp = r.get("predict_patch", "") or ""
            t["predict_patch"] = pp
            _cp = r.get("code_patch")
            t["code_patch"] = _cp if _cp else pp
            t["_recorded_status"] = r.get("status", "")
            merged.append(t)
        else:
            # No Recorded row at all: still emit a placeholder to keep N-in-N-out.
            t["predict_patch"] = ""
            t["code_patch"] = ""
            t["_recorded_status"] = "no_recorded_record"
            merged.append(t)
            skipped_no_recorded += 1
    print(f"Inner join: {len(merged)} instances kept (from {len(tasks)} input, "
          f"{len(result_map)} Recorded results; {skipped_no_recorded} had no Recorded record)")
    tasks = merged

    # eval mode: load model-produced test_patch/test_cmd from --eval-input
    eval_map = {}
    if args.eval and args.eval_input:
        with open(args.eval_input) as f:
            for line in f:
                if line.strip():
                    d = json.loads(line)
                    key = instance_key(d)
                    tp = d.get("test_patch", "")
                    if key and tp and tp.strip():
                        eval_map[key] = {"test_patch": tp, "test_cmd": d.get("test_cmd", "")}
        print(f"Eval mode: loaded {len(eval_map)} model-produced test patches")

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
        tasks = [t for t in tasks if instance_key(t) not in done and t["instance_id"] not in done]

    os.makedirs(os.path.dirname(args.output) or ".", exist_ok=True)
    total = len(tasks)

    def _potential_empty_record(iid, task_data, status="failed"):
        """Schema-aligned empty Potential record (conservation placeholder).
        Field set matches the success record so downstream parsers stay stable."""
        return {
            "instance_id": iid,
            "set": task_data.get("set", ""),
            "repo": task_data.get("repo", ""),
            "status": status,
            "predict_patch": task_data.get("predict_patch", ""),
            "test_patch": "",
            "test_cmd": "",
            "FAIL_TO_PASS": [],
            "PASS_TO_PASS": [],
            "f2p_passed": [],
            "f2p_failed": [],
            "p2p_passed": [],
            "p2p_failed": [],
            "test_count": 0,
            "f2p_success_count": 0,
        }

    def process_one(task_data: dict) -> dict:
        iid = task_data["instance_id"]
        image_name = task_data.get("image", "")
        base_commit = task_data.get("base_commit", "")
        language = task_data.get("language", "")
        test_framework = task_data.get("test_framework", "")
        template = task_data.get("template", "")
        code_patch = task_data.get("code_patch") or task_data.get("predict_patch", "")

        # Conservation placeholder: Recorded produced no predict_patch.
        # schema-aligned empty record (no test generation attempted).
        if not code_patch or not code_patch.strip():
            return _potential_empty_record(iid, task_data,
                                    status=f"no_predict_patch:{task_data.get('_recorded_status','')}")

        if not image_name:
            return _potential_empty_record(iid, task_data, status="no_image")

        work_dir = os.path.join(args.workdir, path_key(task_data))
        os.makedirs(work_dir, exist_ok=True)

        # Determine test_patch source:
        #   gen mode (default): LLM generates test_patch via run_gen_container
        #   eval mode (--eval-input): use model-produced test_patch from --eval-input JSONL
        if args.eval:
            eval_rec = eval_map.get(instance_key(task_data), {})
            if not eval_rec and iid not in duplicate_iids:
                eval_rec = eval_map.get(iid, {})
            test_patch = eval_rec.get("test_patch", "")
            test_cmd = eval_rec.get("test_cmd", "")
            if not test_patch:
                return _potential_empty_record(iid, task_data, status="no_eval_test_patch")
        else:
            # gen mode: Claude Code generates test_solution.patch + test_cmd.txt
            rendered_prompt = PROMPT.render(
                code_patch=code_patch,
                language=language,
                test_framework=test_framework,
                template=template,
            )
            gen_ok, test_patch, test_cmd = run_gen_container(
                instance_id=iid,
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
            if not gen_ok:
                return _potential_empty_record(iid, task_data, status="no_test_patch_gen")

        # Render eval_script from template (Phase 2 on dispatcher side)
        eval_script = render_eval_script(template, test_patch, test_cmd) if template else ""

        # Before test
        before_log = run_before_container(
            image_name=image_name, base_commit=base_commit,
            output_dir=os.path.join(work_dir, "before"),
            eval_script=eval_script, test_patch=test_patch,
            network=eval_network, sanitize_git=sanitize_git)

        # After test
        after_dir = os.path.join(work_dir, "after")
        after_log = run_after_container(
            image_name=image_name, base_commit=base_commit,
            output_dir=after_dir,
            eval_script=eval_script, test_patch=test_patch, code_patch=code_patch,
            network=eval_network, sanitize_git=sanitize_git)

        if os.path.exists(os.path.join(after_dir, "patch_apply_failed.log")):
            record = _potential_empty_record(iid, task_data, status="code_patch_apply_failed")
            record["test_patch"] = test_patch
            record["test_cmd"] = test_cmd
            return record

        # Parse logs
        log_parser = _get_log_parser(test_framework, language)
        before_real = {}
        after_real = {}
        parse_error = None
        if before_log or after_log:
            try:
                before_real, after_real, _before_build_fail, _after_build_fail = parse_and_prepare(
                    before_log,
                    after_log,
                    language=language,
                    test_framework=test_framework,
                    log_parser=log_parser,
                )
            except Exception as e:
                parse_error = f"{type(e).__name__}: {e}"
        if parse_error:
            record = _potential_empty_record(iid, task_data, status="parse_error")
            record["test_patch"] = test_patch
            record["test_cmd"] = test_cmd
            return record

        before_real, after_real = _dedup_status_maps(before_real, after_real)
        before_real, after_real = _dedup_parametrized_tests(before_real, after_real)

        # Match expected funcs from test_patch
        expected_funcs = extract_test_functions_from_patch(test_patch, language, test_framework, test_cmd)
        test_file = ""
        if test_patch:
            for path in re.findall(r'diff --git a/(.+?) b/', test_patch):
                stem = path.rsplit('/', 1)[-1].rsplit('.', 1)[0]
                if stem: test_file = stem; break

        matched_before = match_expected_funcs(expected_funcs, list(before_real.keys()), test_file)
        matched_after = match_expected_funcs(expected_funcs, list(after_real.keys()), test_file)

        # Restrict F2P/P2P classification to tests referenced by test_patch so
        # unrelated tests cannot affect the result.
        matched_names = set(matched_before) | set(matched_after)
        before_real = {t: s for t, s in before_real.items() if t in matched_names}
        after_real = {t: s for t, s in after_real.items() if t in matched_names}
        f2p, _xfail_to_pass, p2p = derive_f2p_p2p_from_maps(before_real, after_real)
        f2p_passed = sorted([t for t in f2p if after_real.get(t) in ("PASSED", "XPASS")])
        f2p_failed = sorted([t for t in f2p if after_real.get(t) not in ("PASSED", "XPASS")])
        p2p_passed = sorted([t for t in p2p if after_real.get(t) in ("PASSED", "XPASS")])
        p2p_failed = sorted([t for t in p2p if after_real.get(t) not in ("PASSED", "XPASS")])
        class_counts = classify_all_tests(before_real, after_real)

        return {
            "instance_id": iid, "set": task_data.get("set", ""), "repo": task_data.get("repo", ""), "status": "success",
            "predict_patch": code_patch, "test_patch": test_patch, "test_cmd": test_cmd,
            "FAIL_TO_PASS": sorted(f2p), "PASS_TO_PASS": sorted(p2p),
            "f2p_passed": f2p_passed,
            "f2p_failed": f2p_failed,
            "p2p_passed": p2p_passed,
            "p2p_failed": p2p_failed,
            "test_count": class_counts.get("test_count", 0),
            "f2p_success_count": class_counts.get("f2p_success_count", 0),
        }

    start_time = time.time()
    ok, fail = 0, 0
    _lock = Lock()

    print(f"Processing {total} instances (concurrency={args.concurrency})...")
    with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        futures = {pool.submit(process_one, t): t for t in tasks}
        for fut in as_completed(futures):
            iid = futures[fut]["instance_id"]
            try:
                record = fut.result()
                with _lock:
                    with open(args.output, 'a') as f:
                        f.write(json.dumps(record, ensure_ascii=False) + '\n')
                    if record.get("status") == "success": ok += 1
                    else: fail += 1
                print(f"[{'OK' if record.get('status')=='success' else 'FAIL'}] {iid}")
            except Exception as e:
                with _lock: fail += 1
                print(f"[ERROR] {iid}: {e}")

    print(f"\nDone: {ok} ok, {fail} fail / {total} total ({time.time()-start_time:.0f}s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())

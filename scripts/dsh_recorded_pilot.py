#!/usr/bin/env python3
"""Active-SWE Recorded stage using DeepSeek Harness (dsh) or cursor-agent headless.

Mirrors goose_recorded_pilot.py: same Docker task containers and evaluation,
but drives agents through:

  - `dsh --profile headless` for API models (DeepSeek, Luna)
  - `cursor-agent -p` for Composer 2.5 regular (same lane as dsh-subagent-cursor)

Usage:
  python scripts/dsh_recorded_pilot.py --config config/dsh-pilot.json
  python scripts/dsh_recorded_pilot.py --config config/dsh-pilot.json --limit 1 --only-model deepseek-v4-flash-high
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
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

SETUP_SETTINGS = Path("/Users/Morley/deepseek-harness-setup/configs/macos/settings.yaml")
CLIPROXY_CLIENT_ENV = Path("/Users/Morley/.config/cliproxy/client.env")
PATCH_TEMPLATE = PROJECT_ROOT / "config/dsh-patches/agent-default-model.template.yml"
CURSOR_ACP_SHIM = Path("/Users/Morley/buzz-composer25-regular-shim/cursor-acp-regular-composer.py")


def parse_env_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    out: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        out[key.strip()] = value.strip().strip("'\"")
    return out


def ensure_cliproxy_env(env: dict[str, str]) -> None:
    """pi-ai cliproxy providers read api keys from process env (apiKeyEnv: CLIPROXY_KEY)."""
    if not env.get("CLIPROXY_KEY") and CLIPROXY_CLIENT_ENV.is_file():
        env.update(parse_env_file(CLIPROXY_CLIENT_ENV))
    env.setdefault("CLIPROXY_KEY", "cliproxyapi-local-key")


def ensure_clinepass_credentials(home: Path) -> None:
    cred_path = home / ".credentials.yaml"
    if not cred_path.is_file():
        cred_path.write_text(
            "version: 1\nrefs:\n  CUSTOM_CLINEPASS_API_KEY: env:CUSTOM_CLINEPASS_API_KEY\n",
            encoding="utf-8",
        )
        cred_path.chmod(0o600)
        return
    text = cred_path.read_text(encoding="utf-8")
    if "CUSTOM_CLINEPASS_API_KEY" in text:
        return
    if "refs:" not in text:
        text = text.rstrip() + "\nrefs:\n"
    cred_path.write_text(
        text.rstrip() + "\n  CUSTOM_CLINEPASS_API_KEY: env:CUSTOM_CLINEPASS_API_KEY\n",
        encoding="utf-8",
    )
    cred_path.chmod(0o600)


def ensure_cliproxy_credentials(home: Path) -> None:
    cred_path = home / ".credentials.yaml"
    if not cred_path.is_file():
        cred_path.write_text(
            "version: 1\nrefs:\n  CLIPROXY_KEY: env:CLIPROXY_KEY\n",
            encoding="utf-8",
        )
        cred_path.chmod(0o600)
        return
    text = cred_path.read_text(encoding="utf-8")
    if "CLIPROXY_KEY" in text:
        return
    if "refs:" not in text:
        text = text.rstrip() + "\nrefs:\n"
    cred_path.write_text(text.rstrip() + "\n  CLIPROXY_KEY: env:CLIPROXY_KEY\n", encoding="utf-8")
    cred_path.chmod(0o600)


def patch_settings_agent_default(
    settings_text: str,
    provider: str,
    model: str,
    reasoning_effort: str | None,
) -> str:
    block_lines = ["agent-default-model:"]
    block_lines.append(f"  provider: {provider}")
    block_lines.append(f"  model: {model}")
    if reasoning_effort:
        block_lines.append(f"  reasoningEffort: {reasoning_effort}")
    block = "\n".join(block_lines) + "\n"

    if re.search(r"(?m)^agent-default-model:\s*$", settings_text):
        return re.sub(
            r"(?ms)^agent-default-model:.*?(?=^\S|\Z)",
            block,
            settings_text,
            count=1,
        )
    return settings_text.rstrip() + "\n\n" + block


def ensure_luna_provider(settings_text: str) -> str:
    if "gpt-5.6-luna-cliproxy:" in settings_text:
        return settings_text
    extra = """
    gpt-5.6-luna-cliproxy:
      displayName: GPT-5.6 Luna via cliproxy
      apiKeyEnv: CLIPROXY_KEY
      api: openai-completions
      baseURL: http://100.69.240.64:8317/v1
      compat:
        supportsDeveloperRole: false
        supportsReasoningEffort: true
        supportsUsageInStreaming: false
      models:
        - id: gpt-5.6-luna
          name: GPT-5.6 Luna via cliproxy (max thinking)
          contextWindow: 1050000
          maxTokens: 128000
          reasoningEfforts:
            low: low
            medium: medium
            high: high
            xhigh: xhigh
            max: max
"""
    if "llm-pi-ai:" not in settings_text:
        return settings_text
    return re.sub(
        r"(?ms)(llm-pi-ai:\s*\n\s*providers:\s*\n)",
        r"\1" + extra,
        settings_text,
        count=1,
    )


def uses_cursor_acp(model_cfg: dict) -> bool:
    return model_cfg.get("provider") == "cursor-acp"


def bootstrap_cursor_acp_profile(isolated_home: Path, src_home: Path) -> None:
    """Reuse host profile + vendor trees; isolate only settings, credentials, sessions."""
    if not CURSOR_ACP_SHIM.is_file():
        raise RuntimeError(f"cursor-acp shim missing: {CURSOR_ACP_SHIM}")
    _symlink_host_dsh_trees(isolated_home, src_home, ("profiles", "vendor"))
    sessions = isolated_home / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)


def bootstrap_operator_preset(isolated_home: Path, src_home: Path) -> None:
    """Operator preset needs host profiles, vendor, and .agent-presets in isolated home."""
    preset = src_home / ".agent-presets" / "operator" / "agent.cordis.yml"
    if not preset.is_file():
        raise RuntimeError(f"operator preset missing: {preset}")
    _symlink_host_dsh_trees(isolated_home, src_home, ("profiles", "vendor", ".agent-presets"))
    sessions = isolated_home / "sessions"
    sessions.mkdir(parents=True, exist_ok=True)


def _symlink_host_dsh_trees(isolated_home: Path, src_home: Path, names: tuple[str, ...]) -> None:
    for name in names:
        src = src_home / name
        if not src.exists():
            raise RuntimeError(f"host DSH_HOME missing {name}: {src}")
        dest = isolated_home / name
        if dest.is_symlink() or dest.is_file():
            dest.unlink()
        elif dest.is_dir():
            shutil.rmtree(dest)
        dest.symlink_to(src, target_is_directory=True)


def prepare_dsh_home(run_root: Path, model_cfg: dict) -> Path:
    """Isolated DSH_HOME with patched settings for one model arm.

    API-model arms keep a minimal home (credentials + settings). Cursor-acp
    Composer arms also bootstrap the headless profile vendor tree so
    ``llm-cursor-acp`` loads inside the isolated home.
    """
    home = run_root / ".dsh-home"
    if home.exists():
        shutil.rmtree(home)
    home.mkdir(parents=True)
    src_home = Path(os.environ.get("DSH_HOME", Path.home() / ".dsh"))

    for name in (".credentials.yaml",):
        src = src_home / name
        if src.is_file():
            dest = home / name
            shutil.copy2(src, dest)
            dest.chmod(0o600)

    settings_src = SETUP_SETTINGS if SETUP_SETTINGS.is_file() else src_home / "settings.yaml"
    settings_text = settings_src.read_text(encoding="utf-8")
    settings_text = ensure_luna_provider(settings_text)
    settings_text = patch_settings_agent_default(
        settings_text,
        provider=model_cfg["provider"],
        model=model_cfg["model"],
        reasoning_effort=model_cfg.get("reasoning_effort"),
    )
    (home / "settings.yaml").write_text(settings_text, encoding="utf-8")
    ensure_cliproxy_credentials(home)
    if model_cfg.get("provider") in {"clinepass-kimi-k3", "clinepass-kimi-k3-cliproxy"}:
        ensure_clinepass_credentials(home)

    if model_cfg.get("dsh_preset") == "operator":
        bootstrap_operator_preset(home, src_home)
    elif uses_cursor_acp(model_cfg):
        bootstrap_cursor_acp_profile(home, src_home)

    return home


def cursor_acp_overlay_patch(model_cfg: dict) -> Path | None:
    if not uses_cursor_acp(model_cfg):
        return None
    model = (model_cfg.get("model") or "").lower()
    if "kimi" in model:
        path = PROJECT_ROOT / "config/dsh-patches/cursor-acp-kimi-k3-high.patch.yml"
        return path if path.is_file() else None
    return None


def operator_preset_patch(dsh_home: Path) -> Path | None:
    patch = dsh_home / ".agent-presets" / "operator" / "agent.cordis.yml"
    return patch if patch.is_file() else None


def build_dsh_env(extra: dict[str, str], dsh_home: Path) -> dict[str, str]:
    base_path = [
        "/opt/homebrew/bin",
        "/Users/Morley/.local/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    merged: dict[str, str] = {}
    passthrough_keys = {
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "LANG",
        "LC_ALL",
        "TMPDIR",
        "PATH",
    }
    for key, value in os.environ.items():
        upper = key.upper()
        if key in passthrough_keys:
            merged[key] = value
        elif upper.startswith("CLIPROXY_"):
            merged[key] = value
        elif upper.startswith("CUSTOM_"):
            merged[key] = value
        elif upper.endswith("_API_KEY"):
            merged[key] = value
        elif upper.startswith("DSH_") and upper != "DSH_HOME":
            merged[key] = value
    merged["PATH"] = ":".join(base_path)
    merged["DSH_HOME"] = str(dsh_home)
    merged["DSH_TELEMETRY_DISABLED"] = "1"
    merged["DSH_PERMISSION_MODE"] = "danger-full-access"
    merged["DSH_TOOLS_MODE"] = "native"
    merged.update(extra)
    ensure_cliproxy_env(merged)
    return merged


def write_model_patch(run_root: Path, model_cfg: dict) -> Path:
    template = PATCH_TEMPLATE.read_text(encoding="utf-8")
    text = template.replace("__PROVIDER__", model_cfg["provider"]).replace(
        "__MODEL__", model_cfg["model"]
    )
    patch_path = run_root / f"patch-{model_cfg['id']}.yml"
    patch_path.write_text(text, encoding="utf-8")
    return patch_path


def patch_stable(path: Path, stable_seconds: int) -> bool:
    if not path.is_file() or path.stat().st_size == 0:
        return False
    return (time.time() - path.stat().st_mtime) >= max(1, stable_seconds)


STREAM_RETRY_MARKERS = (
    "stream disconnected",
    "stream closed before response.completed",
    "pi_ai_error",
)


def is_retriable_stream_failure(
    code: int, output: str, patch_done_file: Path | None, patch_stable_seconds: int
) -> bool:
    if patch_done_file and patch_stable(patch_done_file, patch_stable_seconds):
        return False
    lowered = output.lower()
    if any(marker in lowered for marker in STREAM_RETRY_MARKERS):
        return True
    return code == 124 and not (patch_done_file and patch_done_file.is_file())


def _run_dsh_once(
    prompt: str,
    model_cfg: dict,
    dsh_home: Path,
    patch_dir: Path,
    dsh_bin: str,
    dsh_profile: str,
    timeout_seconds: int,
    log_path: Path,
    env: dict[str, str],
    patch_done_file: Path | None = None,
    patch_stable_seconds: int = 20,
    *,
    append_log: bool = False,
) -> tuple[int, str]:
    patch_path = write_model_patch(patch_dir, model_cfg)
    merged = build_dsh_env(env, dsh_home)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        dsh_bin,
        "--profile",
        dsh_profile,
        "--patch",
        str(patch_path),
    ]
    op_patch = operator_preset_patch(dsh_home)
    if op_patch:
        cmd.extend(["--patch", str(op_patch)])
    overlay = cursor_acp_overlay_patch(model_cfg)
    if overlay:
        cmd.extend(["--patch", str(overlay)])
    cmd.append(prompt)
    output_chunks: list[str] = []
    output_lock = threading.Lock()

    with log_path.open("a" if append_log else "w", encoding="utf-8") as log:
        if append_log:
            log.write(f"\n\n=== dsh retry at {time.strftime('%H:%M:%S')} ===\n")
        else:
            log.write(f"# {' '.join(shlex.quote(c) for c in cmd[:6])} <prompt>\n")
        log.flush()
        proc = subprocess.Popen(
            cmd,
            env=merged,
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
        assert proc.stdout is not None

        def drain_stdout() -> None:
            for line in proc.stdout:
                with output_lock:
                    output_chunks.append(line)
                log.write(line)
                log.flush()

        reader = threading.Thread(target=drain_stdout, daemon=True)
        reader.start()

        deadline = time.time() + timeout_seconds
        patch_reason = ""
        while time.time() < deadline:
            code = proc.poll()
            if code is not None:
                reader.join(timeout=5)
                output = "".join(output_chunks)
                return code, output
            if patch_done_file and patch_stable(patch_done_file, patch_stable_seconds):
                patch_reason = "patch_stable"
                log.write(
                    f"\n[{time.strftime('%H:%M:%S')}] patch stable for "
                    f"{patch_stable_seconds}s, terminating dsh\n"
                )
                log.flush()
                proc.terminate()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)
                reader.join(timeout=5)
                output = "".join(output_chunks)
                return 0 if patch_reason else proc.returncode or 0, output
            time.sleep(0.2)

        proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        reader.join(timeout=5)
        log.write("\n[TIMEOUT]\n")
        log.flush()
        return 124, "".join(output_chunks)


def run_dsh(
    prompt: str,
    model_cfg: dict,
    dsh_home: Path,
    patch_dir: Path,
    dsh_bin: str,
    dsh_profile: str,
    timeout_seconds: int,
    log_path: Path,
    env: dict[str, str],
    patch_done_file: Path | None = None,
    patch_stable_seconds: int = 20,
) -> tuple[int, str]:
    max_retries = int(model_cfg.get("stream_retries", 2))
    combined_output = ""
    code = 1
    for attempt in range(max_retries + 1):
        code, output = _run_dsh_once(
            prompt=prompt,
            model_cfg=model_cfg,
            dsh_home=dsh_home,
            patch_dir=patch_dir,
            dsh_bin=dsh_bin,
            dsh_profile=dsh_profile,
            timeout_seconds=timeout_seconds,
            log_path=log_path,
            env=env,
            patch_done_file=patch_done_file,
            patch_stable_seconds=patch_stable_seconds,
            append_log=attempt > 0,
        )
        combined_output += output
        if patch_done_file and patch_stable(patch_done_file, patch_stable_seconds):
            return 0, combined_output
        if code == 0:
            return code, combined_output
        if attempt >= max_retries or not is_retriable_stream_failure(
            code, output, patch_done_file, patch_stable_seconds
        ):
            return code, combined_output
        time.sleep(10)
    return code, combined_output


def run_cursor_headless(
    prompt_file: Path,
    model: str,
    timeout_seconds: int,
    log_path: Path,
    patch_done_file: Path | None = None,
    patch_stable_seconds: int = 20,
) -> tuple[int, str]:
    cmd = [
        sys.executable,
        str(PROJECT_ROOT / "scripts" / "cursor_headless_oneshot.py"),
        "--prompt-file",
        str(prompt_file),
        "--log-file",
        str(log_path),
        "--timeout",
        str(timeout_seconds),
        "--model",
        model,
        "--cwd",
        str(PROJECT_ROOT),
    ]
    if patch_done_file:
        cmd.extend(
            [
                "--patch-done-file",
                str(patch_done_file),
                "--patch-stable-seconds",
                str(patch_stable_seconds),
            ]
        )
    with log_path.open("w", encoding="utf-8") as log:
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


def run_agent(
    mode: str,
    prompt: str,
    prompt_file: Path,
    model_cfg: dict,
    dsh_home: Path | None,
    patch_dir: Path,
    dsh_bin: str,
    dsh_profile: str,
    timeout_seconds: int,
    log_path: Path,
    env: dict[str, str],
    patch_done_file: Path | None = None,
    patch_stable_seconds: int = 20,
) -> tuple[int, str]:
    if mode == "cursor-headless":
        return run_cursor_headless(
            prompt_file=prompt_file,
            model=model_cfg.get("model", "composer-2.5[fast=false]"),
            timeout_seconds=timeout_seconds,
            log_path=log_path,
            patch_done_file=patch_done_file,
            patch_stable_seconds=patch_stable_seconds,
        )
    if dsh_home is None:
        raise RuntimeError("dsh_home required for dsh mode")
    return run_dsh(
        prompt=prompt,
        model_cfg=model_cfg,
        dsh_home=dsh_home,
        patch_dir=patch_dir,
        dsh_bin=dsh_bin,
        dsh_profile=dsh_profile,
        timeout_seconds=timeout_seconds,
        log_path=log_path,
        env=env,
        patch_done_file=patch_done_file,
        patch_stable_seconds=patch_stable_seconds,
    )


def run_model_arm(
    model_cfg: dict,
    tasks: list[dict],
    run_root: Path,
    timeout_seconds: int,
    model_budget_seconds: int,
    dsh_bin: str,
    dsh_profile: str,
) -> dict:
    model_id = model_cfg["id"]
    mode = model_cfg.get("mode", "dsh")
    env = dict(model_cfg.get("env") or {})
    if env_file := model_cfg.get("env_file"):
        env.update(parse_env_file(Path(env_file)))
    ensure_cliproxy_env(env)
    out_dir = run_root / model_id
    out_dir.mkdir(parents=True, exist_ok=True)
    results_path = out_dir / "recorded.jsonl"
    dsh_home = None
    if mode == "dsh":
        dsh_home = prepare_dsh_home(out_dir, model_cfg)
    metrics = {
        "model_id": model_id,
        "harness": (
            "dsh-cursor-acp"
            if mode == "dsh" and uses_cursor_acp(model_cfg)
            else ("dsh" if mode == "dsh" else "cursor-headless")
        ),
        "mode": mode,
        "provider": model_cfg.get("provider", ""),
        "model": model_cfg.get("model", ""),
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

    if mode == "dsh" and uses_cursor_acp(model_cfg):
        harness_label = "DeepSeek Harness (cursor-acp)"
    elif mode == "dsh":
        harness_label = "DeepSeek Harness"
    else:
        harness_label = "cursor-agent"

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
            agent_log = work_dir / "agent.log"
            container = f"dsh-aswe-{slugify(instance_id)}"

            try:
                start_task_container(container, image)
                sanitize_container_git(container)

                base_prompt = PATCH_GEN_PROMPT.render(
                    files_pending_review=task.get("files_pending_review", [])
                )
                prompt = build_container_prompt(base_prompt, container, patch_path, harness_label)
                prompt_file = work_dir / "prompt.txt"
                prompt_file.write_text(prompt, encoding="utf-8")

                task_timeout = timeout_seconds
                if left is not None:
                    task_timeout = min(timeout_seconds, max(60, left - 30))

                agent_code, _ = run_agent(
                    mode=mode,
                    prompt=prompt,
                    prompt_file=prompt_file,
                    model_cfg=model_cfg,
                    dsh_home=dsh_home,
                    patch_dir=out_dir,
                    dsh_bin=dsh_bin,
                    dsh_profile=dsh_profile,
                    timeout_seconds=task_timeout,
                    log_path=agent_log,
                    env=env,
                    patch_done_file=patch_path,
                )
                patch = extract_patch(container, patch_path)
                if not patch.strip():
                    rec = {
                        "instance_id": instance_id,
                        "status": "no_patch_gen",
                        "agent_exit": agent_code,
                    }
                    metrics["failed"] += 1
                else:
                    (work_dir / "solution.patch").write_text(patch)
                    rec = evaluate_task(task, patch, work_dir)
                    rec["agent_exit"] = agent_code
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
    metrics["resolve_rate"] = metrics["resolved"] / metrics["tasks"] if metrics["tasks"] else 0.0
    (out_dir / "metrics.json").write_text(json.dumps(metrics, indent=2) + "\n")
    return metrics


def main() -> int:
    parser = argparse.ArgumentParser(description="Active-SWE Recorded pilot via DeepSeek Harness")
    parser.add_argument("--config", default="config/dsh-pilot.json")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--only-model", action="append", default=[])
    parser.add_argument("--only-instance", action="append", default=[])
    parser.add_argument("--timeout-seconds", type=int, default=0)
    parser.add_argument("--model-budget-seconds", type=int, default=0)
    args = parser.parse_args()

    cfg_path = (PROJECT_ROOT / args.config).resolve()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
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
    run_root = (PROJECT_ROOT / cfg.get("output_root", "runs/dsh-pilot") / cfg.get("id", "pilot") / ts).resolve()
    run_root.mkdir(parents=True, exist_ok=True)
    (run_root / "input.jsonl").write_text("\n".join(json.dumps(t) for t in tasks) + "\n")

    timeout_seconds = args.timeout_seconds or int(cfg.get("timeout_seconds", 3600))
    model_budget_seconds = args.model_budget_seconds or int(cfg.get("model_budget_seconds", 0))
    dsh_bin = cfg.get("dsh_bin", "dsh")
    dsh_profile = cfg.get("dsh_profile", "headless")

    models = cfg.get("models", [])
    if args.only_model:
        allowed = set(args.only_model)
        models = [m for m in models if m["id"] in allowed]

    summary = []
    for model_cfg in models:
        print(
            f"\n=== DSH harness: {model_cfg['id']} "
            f"({model_cfg.get('mode', 'dsh')} / {model_cfg.get('model', '')}"
            f"{'; preset ' + model_cfg['dsh_preset'] if model_cfg.get('dsh_preset') else ''}) ==="
        )
        if model_budget_seconds:
            print(f"    budget: {model_budget_seconds}s per model")
        metrics = run_model_arm(
            model_cfg,
            tasks,
            run_root,
            timeout_seconds,
            model_budget_seconds,
            dsh_bin,
            dsh_profile,
        )
        summary.append(metrics)
        print(json.dumps(metrics, indent=2))

    (run_root / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(f"\nDone. Run root: {run_root}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

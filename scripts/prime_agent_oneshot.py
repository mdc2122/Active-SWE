#!/usr/bin/env python3
"""Run one Active-SWE task via headless prime-agent (JSON event stream)."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path


def resolve_prime_agent() -> str:
    for candidate in (
        os.environ.get("PRIME_AGENT_BIN", ""),
        "/opt/homebrew/bin/prime-agent",
        "prime-agent",
    ):
        if candidate and (candidate == "prime-agent" or Path(candidate).is_file()):
            return candidate
    return "prime-agent"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--log-file", default="")
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--provider", default="cursor-acp")
    parser.add_argument("--model", default="composer-2.5")
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--patch-done-file", default="")
    parser.add_argument("--patch-stable-seconds", type=int, default=20)
    parser.add_argument("--max-turns", type=int, default=100)
    parser.add_argument("--thinking", default="")
    args = parser.parse_args()

    prompt_path = Path(args.prompt_file).resolve()
    if not prompt_path.is_file():
        raise SystemExit(f"prompt file not found: {prompt_path}")

    agent = resolve_prime_agent()
    cmd = [
        agent,
        "--provider",
        args.provider,
        "--model",
        args.model,
        "--mode",
        "json",
        "--no-session",
        "--autonomous-max-turns",
        str(args.max_turns),
        "--cwd",
        args.cwd,
    ]
    if args.thinking:
        cmd.extend(["--thinking", args.thinking])
    cmd.append(f"@{prompt_path}")

    env = os.environ.copy()
    env.setdefault("PRIME_AGENT_TELEMETRY_DISABLED", "1")

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=args.cwd,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.time() + args.timeout
        patch_path = Path(args.patch_done_file) if args.patch_done_file else None
        output_lines: list[str] = []
        assert proc.stdout is not None
        while time.time() < deadline:
            line = proc.stdout.readline()
            if line:
                output_lines.append(line)
            code = proc.poll()
            if code is not None:
                rest = proc.stdout.read() if proc.stdout else ""
                if rest:
                    output_lines.append(rest)
                output = "".join(output_lines)
                if args.log_file:
                    Path(args.log_file).write_text(
                        f"# {' '.join(cmd[:8])} ...\n{output}\n",
                        encoding="utf-8",
                    )
                print(output, end="")
                return code
            if patch_path and patch_path.is_file() and patch_path.stat().st_size > 0:
                age = time.time() - patch_path.stat().st_mtime
                if age >= max(1, args.patch_stable_seconds):
                    proc.terminate()
                    try:
                        proc.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=10)
                    rest = proc.stdout.read() if proc.stdout else ""
                    output = "".join(output_lines) + rest + "\n[patch stable, terminated]\n"
                    if args.log_file:
                        Path(args.log_file).write_text(
                            f"# {' '.join(cmd[:8])} ...\n{output}\n",
                            encoding="utf-8",
                        )
                    print(output, end="")
                    return 0
            if not line:
                time.sleep(0.05)
        proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        rest = proc.stdout.read() if proc.stdout else ""
        output = "".join(output_lines) + rest + "\n[TIMEOUT]\n"
        if args.log_file:
            Path(args.log_file).write_text(
                f"# {' '.join(cmd[:8])} ...\n{output}\n",
                encoding="utf-8",
            )
        print(output, end="")
        return 124
    except Exception as exc:
        if args.log_file:
            Path(args.log_file).write_text(f"[ERROR] {exc}\n", encoding="utf-8")
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

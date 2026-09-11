#!/usr/bin/env python3
"""Run one Active-SWE task via headless cursor-agent (-p), not Goose/ACP."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path


def resolve_cursor_agent() -> str:
    for candidate in (
        os.environ.get("CURSOR_AGENT_BIN", ""),
        "/Users/Morley/.local/bin/cursor-agent",
        "cursor-agent",
    ):
        if candidate and (candidate == "cursor-agent" or Path(candidate).is_file()):
            return candidate
    return "cursor-agent"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--log-file", default="")
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--model", default="composer-2.5[fast=false]")
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--patch-done-file", default="")
    parser.add_argument("--patch-stable-seconds", type=int, default=20)
    args = parser.parse_args()

    prompt = Path(args.prompt_file).read_text(encoding="utf-8")
    if len(prompt) > 28000:
        raise SystemExit(f"prompt too large for cursor-agent argv budget: {len(prompt)} chars")

    agent = resolve_cursor_agent()
    cmd = [
        agent,
        "-p",
        "--force",
        "--trust",
        "--model",
        args.model,
        "--output-format",
        "text",
        prompt,
    ]

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=args.cwd,
            env=os.environ.copy(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        deadline = time.time() + args.timeout
        patch_path = Path(args.patch_done_file) if args.patch_done_file else None
        while time.time() < deadline:
            code = proc.poll()
            if code is not None:
                output = proc.stdout.read() if proc.stdout else ""
                if args.log_file:
                    Path(args.log_file).write_text(
                        f"# {' '.join(cmd[:6])} ...\n{output}\n",
                        encoding="utf-8",
                    )
                print(output)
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
                    output = proc.stdout.read() if proc.stdout else ""
                    output += "\n[patch stable, terminated]\n"
                    if args.log_file:
                        Path(args.log_file).write_text(
                            f"# {' '.join(cmd[:6])} ...\n{output}\n",
                            encoding="utf-8",
                        )
                    print(output)
                    return 0
            time.sleep(0.2)
        proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass
        output = proc.stdout.read() if proc.stdout else ""
        output += "\n[TIMEOUT]\n"
        if args.log_file:
            Path(args.log_file).write_text(
                f"# {' '.join(cmd[:6])} ...\n{output}\n",
                encoding="utf-8",
            )
        print(output)
        return 124
    except Exception as exc:
        if args.log_file:
            Path(args.log_file).write_text(f"[ERROR] {exc}\n", encoding="utf-8")
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

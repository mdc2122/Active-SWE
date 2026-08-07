"""Bootstrap the public Active-SWE project, then delegate to its controller.

This file lets the skill be copied into a Claude Code installation by itself:
the benchmark source is fetched on demand rather than assumed to be present.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path


REPO_URL = "https://github.com/XLearning-SCU/Active-SWE.git"


def ensure_git() -> None:
    if shutil.which("git"):
        return
    raise RuntimeError(
        "git is required to download the source; install it explicitly or "
        "provide an existing Active-SWE checkout with --source-dir"
    )


def parse_args() -> tuple[argparse.Namespace, list[str]]:
    parser = argparse.ArgumentParser(description="Fetch Active-SWE then run its local evaluation controller")
    parser.add_argument(
        "--workspace",
        default=os.environ.get("ACTIVE_SWE_WORKSPACE", "./active-swe-workspace"),
    )
    parser.add_argument("--source-dir", default="", help="Existing Active-SWE checkout; skip cloning when valid")
    parser.add_argument("--ref", default="", help="Optional git ref to clone or update")
    return parser.parse_known_args()


def ensure_source(args: argparse.Namespace) -> Path:
    root = Path(args.source_dir or args.workspace).expanduser().resolve()
    if root.is_dir() and (root / "pyproject.toml").is_file() and (root / "active_swe").is_dir():
        return root
    if root.exists() and any(root.iterdir()):
        raise RuntimeError("workspace exists but is not an Active-SWE checkout")
    ensure_git()
    root.parent.mkdir(parents=True, exist_ok=True)
    command = ["git", "clone", "--depth", "1"]
    if args.ref:
        command.extend(["--branch", args.ref])
    command.extend([REPO_URL, str(root)])
    result = subprocess.run(command)
    if result.returncode:
        raise RuntimeError("failed to clone Active-SWE from GitHub")
    if not (root / "pyproject.toml").is_file() or not (root / "active_swe").is_dir():
        raise RuntimeError(
            "the public repository does not contain the Active-SWE v0.4 "
            "evaluation source; publish it there or use --source-dir"
        )
    return root


def main() -> int:
    args, controller_args = parse_args()
    source = ensure_source(args)
    command = [
        sys.executable,
        "-m",
        "active_swe.run_evaluation",
        "--project-root",
        str(source),
        *controller_args,
    ]
    return subprocess.run(command, cwd=source).returncode


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(2)
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(2)

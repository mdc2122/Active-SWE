"""Derive container paths from image metadata at runtime.

Published source uses relative protocol names.  Docker bind destinations are
resolved only after reading the selected image's configured working directory;
the resolved values are never written to result files or logs.
"""

from __future__ import annotations

import json
import posixpath
import subprocess
from functools import lru_cache


OUTPUT_DIR = ".active-swe-output"
TEMP_DIR = ".active-swe-tmp"
TOOLS_DIR = ".active-swe-tools"
TUNNEL_DIR = ".active-swe-api"
TUNNEL_SOCKET = posixpath.join(TUNNEL_DIR, "model-api.sock")
TUNNEL_BRIDGE = posixpath.join(TUNNEL_DIR, "bridge")


@lru_cache(maxsize=256)
def image_workdir(image: str) -> str:
    """Return the absolute workdir declared by a local Docker image."""
    result = subprocess.run(
        [
            "docker",
            "image",
            "inspect",
            "--format",
            "{{json .Config.WorkingDir}}",
            image,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError("cannot inspect the selected container image")
    try:
        configured = json.loads(result.stdout.strip())
    except json.JSONDecodeError as exc:
        raise RuntimeError("container image workdir metadata is invalid") from exc
    if not isinstance(configured, str) or not posixpath.isabs(configured):
        raise RuntimeError(
            "container image must declare an absolute working directory"
        )
    return posixpath.normpath(configured)


@lru_cache(maxsize=256)
def image_architecture(image: str) -> str:
    """Return Docker's normalized architecture for a local task image."""
    result = subprocess.run(
        [
            "docker",
            "image",
            "inspect",
            "--format",
            "{{json .Architecture}}",
            image,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode:
        raise RuntimeError("cannot inspect the selected container image")
    try:
        architecture = json.loads(result.stdout.strip())
    except json.JSONDecodeError as exc:
        raise RuntimeError("container image architecture metadata is invalid") from exc
    if architecture not in {"amd64", "arm64"}:
        raise RuntimeError(
            f"unsupported container image architecture: {architecture or 'unknown'}"
        )
    return architecture


def resolve_in_workdir(image: str, relative_path: str) -> str:
    """Resolve a validated relative protocol path inside an image workdir."""
    if not relative_path or posixpath.isabs(relative_path):
        raise ValueError("container protocol paths must be relative")
    normalized = posixpath.normpath(relative_path)
    if normalized == ".." or normalized.startswith("../"):
        raise ValueError("container protocol paths cannot escape the workdir")
    return posixpath.join(image_workdir(image), normalized)


def resolve_mount_target(image: str, target: str) -> str:
    """Resolve a relative bind target while preserving Docker's read-only flag."""
    read_only = target.endswith(":ro")
    relative = target[:-3] if read_only else target
    resolved = resolve_in_workdir(image, relative)
    return f"{resolved}:ro" if read_only else resolved

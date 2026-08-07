"""Locate the real Claude Code executable for a read-only container mount."""

from __future__ import annotations

import os
from pathlib import Path


def resolve_tools_dir(tools_dir: str) -> str:
    """Return the directory containing a real ``claude`` or ``claude.exe``.

    npm commonly exposes ``node_modules/.bin/claude`` as a symlink. Mounting
    only that directory leaves its target unavailable inside the task container,
    so resolve the link before creating the bind mount.
    """
    if not tools_dir:
        return ""
    path = Path(tools_dir).expanduser()
    candidates = [path] if path.is_file() else [path / "claude", path / "claude.exe"]
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate.resolve().parent)
    return str(path)

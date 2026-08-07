"""Load the shared Claude Code anti-cheating tool policy."""

from __future__ import annotations

import re
from pathlib import Path


_RULE_RE = re.compile(r"^(?:[A-Za-z][A-Za-z0-9_-]*|Bash\(.+\))$")


def policy_path() -> Path:
    return Path(__file__).resolve().with_name("claude_disallowed_tools.txt")


def disallowed_tools() -> str:
    """Return validated, comma-separated Claude Code tool rules.

    Whole-tool names and parameterized Bash rules are supported.  Any unknown
    non-comment format fails closed so a typo cannot weaken an official run.
    """
    path = policy_path()
    rules: list[str] = []
    invalid: list[str] = []
    for line_number, line in enumerate(
        path.read_text(encoding="utf-8").splitlines(), start=1
    ):
        rule = line.strip()
        if not rule or rule.startswith("#"):
            continue
        if _RULE_RE.fullmatch(rule):
            rules.append(rule)
        else:
            invalid.append(f"line {line_number}")
    if invalid:
        raise RuntimeError(
            "Invalid Claude tool policy rule at " + ", ".join(invalid)
        )
    if not rules:
        raise RuntimeError("Claude tool policy contains no rules")
    return ",".join(dict.fromkeys(rules))

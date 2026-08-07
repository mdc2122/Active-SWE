"""Validate Active-SWE JSONL files.

This is a data-only check. It does not run Docker, mutate images, or write data.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any


REQUIRED_FIELDS = [
    "instance_id",
    "repo",
    "base_commit",
    "patch",
    "set",
    "language",
    "merged_at",
    "image",
    "files_pending_review",
    "major_category",
    "test_framework",
    "log_parser",
    "template",
    "eval_script",
    "FAIL_TO_PASS",
    "PASS_TO_PASS",
    "source_f2p",
    "source_p2p",
    "edit_hunks",
]

CHECKOUT_RE = re.compile(
    r"^\s*git\s+checkout\s+(?:[0-9a-f]{7,40}|\"?\$\{?BASE_COMMIT\}?\"?)\b.*$",
    re.MULTILINE,
)


def iter_jsonl(path: Path):
    with path.open(encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            if not line.strip():
                continue
            yield lineno, json.loads(line)


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_f2p_union(source_f2p: Any) -> set[str]:
    out: set[str] = set()
    if not isinstance(source_f2p, dict):
        return out
    for vals in source_f2p.values():
        if isinstance(vals, list):
            out.update(str(v) for v in vals)
        elif isinstance(vals, str):
            out.add(vals)
    return out


def check_file(path: Path) -> dict[str, Any]:
    rows = 0
    by_set: dict[str, list[str]] = defaultdict(list)
    bad_fields = []
    bad_base_commit = []
    missing_required_values = []
    checkout_hits = []
    source_f2p_missing = []
    template_missing_slots = []
    bad_category_shape = []

    for lineno, row in iter_jsonl(path):
        rows += 1
        iid = row.get("instance_id", "")
        split = row.get("set", "")
        by_set[split].append(iid)

        if list(row.keys()) != REQUIRED_FIELDS:
            bad_fields.append({"line": lineno, "instance_id": iid, "keys": list(row.keys())})

        for key in ("instance_id", "repo", "set", "language", "base_commit", "image", "files_pending_review", "patch", "template", "eval_script", "FAIL_TO_PASS"):
            value = row.get(key)
            if value in ("", None, []):
                missing_required_values.append({"line": lineno, "instance_id": iid, "field": key})

        base_commit = row.get("base_commit", "")
        if not re.fullmatch(r"[0-9a-f]{40}", str(base_commit)):
            bad_base_commit.append({"line": lineno, "instance_id": iid, "base_commit": base_commit})

        template = row.get("template") or ""
        if "[TEST_PATCH]" not in template or "[TEST_CMD]" not in template:
            template_missing_slots.append({"line": lineno, "instance_id": iid})

        if CHECKOUT_RE.findall(row.get("eval_script") or ""):
            checkout_hits.append({"line": lineno, "instance_id": iid})

        for field in ("major_category",):
            if not isinstance(row.get(field), list):
                bad_category_shape.append({"line": lineno, "instance_id": iid, "field": field})

        f2p = set(row.get("FAIL_TO_PASS") or [])
        missing = sorted(f2p - source_f2p_union(row.get("source_f2p")))
        if missing:
            source_f2p_missing.append({
                "line": lineno,
                "set": split,
                "instance_id": iid,
                "missing_examples": missing[:5],
                "missing_count": len(missing),
            })

    duplicate_within_set = {
        split: [iid for iid, count in Counter(ids).items() if iid and count > 1]
        for split, ids in by_set.items()
    }
    cross_set_dup_count = sum(
        count > 1 for count in Counter(iid for ids in by_set.values() for iid in ids).values()
    )
    errors = {
        "bad_fields": bad_fields[:10],
        "bad_base_commit": bad_base_commit[:10],
        "missing_required_values": missing_required_values[:10],
        "duplicate_within_set": {k: v[:10] for k, v in duplicate_within_set.items() if v},
        "template_missing_slots": template_missing_slots[:10],
        "evalscript_checkout_hits": checkout_hits[:10],
        "bad_category_shape": bad_category_shape[:10],
        "source_f2p_missing": source_f2p_missing[:10],
    }
    ok = not any(errors.values())
    return {
        "source_sha256": sha256(path),
        "rows": rows,
        "sets": {k: len(v) for k, v in by_set.items()},
        "cross_set_duplicate_instance_ids": cross_set_dup_count,
        "ok": ok,
        "errors": errors,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="+", help="JSONL files exported from Hugging Face")
    parser.add_argument("--output", default="")
    args = parser.parse_args()

    reports = [check_file(Path(p)) for p in args.paths]
    result = {"ok": all(r["ok"] for r in reports), "data": reports}
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Send one user prompt to `goose acp` with streaming trace logs.

Stock Goose 1.47+ exposes the ``cursor-agent`` provider over ACP. External
clients must (1) set ``GOOSE_PROVIDER`` in the child env, (2) send
``mcpServers`` on ``session/new``, and (3) call ``session/set_config_option``
for ``provider`` / ``model`` before ``session/prompt`` — otherwise Goose returns
``Provider not set``.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, timezone
from typing import Any


SHIM_BIN = "/Users/Morley/buzz-composer25-regular-shim/bin"
DEFAULT_PATH = ":".join(
    [
        SHIM_BIN,
        "/Users/Morley/.local/bin",
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
)

# Cursor-billed providers: never leave model on current/auto (routes to Grok).
CURSOR_BILLING_PROVIDERS = frozenset({"cursor-agent", "cursor-acp"})
COMPOSER_REGULAR_MODEL = "composer-2.5"
CURSOR_AUTO_MODEL_ALIASES = frozenset({"", "current", "auto"})


def pinned_cursor_model(provider: str, model: str) -> str:
    if provider in CURSOR_BILLING_PROVIDERS and model in CURSOR_AUTO_MODEL_ALIASES:
        return COMPOSER_REGULAR_MODEL
    return model


def ts() -> str:
    return datetime.now(timezone.utc).strftime("%H:%M:%S")


def format_update(params: dict[str, Any]) -> str | None:
    update = params.get("update") or {}
    kind = update.get("sessionUpdate") or update.get("type") or ""
    if kind == "agent_message_chunk":
        content = update.get("content") or {}
        text = content.get("text") or content.get("content") or ""
        if text:
            return text
    if kind == "agent_thought_chunk":
        content = update.get("content") or {}
        text = content.get("text") or ""
        if text:
            return f"[thought] {text}"
    if kind in {"tool_call", "tool_call_update"}:
        title = update.get("title") or update.get("toolName") or update.get("name") or kind
        status = update.get("status") or ""
        raw = update.get("rawInput") or update.get("arguments") or update.get("input")
        if isinstance(raw, dict):
            cmd = raw.get("command") or raw.get("cmd") or raw.get("path") or ""
            if cmd:
                return f"  ▸ {title}\n    command: {cmd}"
        if isinstance(raw, str) and raw.strip():
            preview = raw.strip().replace("\n", " ")[:240]
            return f"  ▸ {title}\n    input: {preview}"
        content = update.get("content")
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                text = block.get("text") or block.get("content") or ""
                if text:
                    preview = str(text).strip().replace("\n", " ")[:240]
                    return f"  ▸ {title}\n    {preview}"
        if status:
            return f"  ▸ {title} ({status})"
        return f"  ▸ {title}"
    if kind == "session_info_update":
        title = update.get("title")
        if title:
            return f"[session] {title}"
    if kind == "usage_update":
        used = update.get("used")
        size = update.get("size")
        if used is not None and size is not None:
            return f"[usage] {used}/{size} tokens"
    if kind:
        return f"[{kind}]"
    return None


class TraceWriter:
    def __init__(self, log_file: str, trace_file: str, jsonl_file: str) -> None:
        self.log_file = log_file
        self.trace_file = trace_file
        self.jsonl_file = jsonl_file
        self._lock = threading.Lock()
        header = f"# goose acp trace started {datetime.now(timezone.utc).isoformat()}\n"
        for path in (log_file, trace_file, jsonl_file):
            if path:
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(header)

    def write_json(self, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False)
        with self._lock:
            if self.jsonl_file:
                with open(self.jsonl_file, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            if self.log_file:
                with open(self.log_file, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")

    def write_human(self, text: str) -> None:
        if not text:
            return
        with self._lock:
            if self.trace_file:
                with open(self.trace_file, "a", encoding="utf-8") as fh:
                    fh.write(text)
                    if not text.endswith("\n"):
                        fh.write("\n")
                    fh.flush()


PROMPT_STOP_REASONS = {
    "end_turn",
    "max_tokens",
    "cancelled",
    "stop",
    "completed",
    "end",
}


class AcpDispatcher:
    """Background stdout reader: index JSON-RPC, stream trace, signal completions."""

    def __init__(self, trace: TraceWriter, request_methods: dict[int, str]) -> None:
        self.trace = trace
        self.request_methods = request_methods
        self.raw_stdout: deque[str] = deque()
        self.responses: dict[int, dict[str, Any]] = {}
        self.prompt_done = threading.Event()
        self.session_ended = threading.Event()
        self.last_activity = time.time()
        self._lock = threading.Lock()

    def note_activity(self) -> None:
        self.last_activity = time.time()

    def read_stdout(self, stdout) -> None:
        for raw in iter(stdout.readline, b""):
            if not raw:
                break
            self.raw_stdout.append(raw.decode(errors="replace"))
            self.drain_lines()

    def drain_lines(self) -> None:
        while self.raw_stdout:
            line = self.raw_stdout.popleft()
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                self.trace.write_human(f"[{ts()}] non-json: {line.rstrip()}")
                continue

            self.note_activity()
            self.trace.write_json({"direction": "recv", "ts": ts(), **msg})
            req_id = msg.get("id")
            if req_id is not None and ("result" in msg or "error" in msg):
                with self._lock:
                    self.responses[req_id] = msg
                method = self.request_methods.get(req_id, "")
                if method == "session/prompt":
                    stop = (msg.get("result") or {}).get("stopReason")
                    if stop in PROMPT_STOP_REASONS:
                        self.prompt_done.set()
                continue

            method = msg.get("method", "")
            if method in {"session/update", "session/update_status", "_goose/session/update"}:
                params = msg.get("params") or {}
                formatted = format_update(params)
                if formatted:
                    prefix = "" if formatted.startswith(("  ▸", "[")) else f"[{ts()}] "
                    self.trace.write_human(f"{prefix}{formatted}")
            elif method == "session/end":
                self.session_ended.set()

    def pop_response(self, req_id: int) -> dict[str, Any] | None:
        with self._lock:
            return self.responses.pop(req_id, None)

    def has_response(self, req_id: int) -> bool:
        with self._lock:
            return req_id in self.responses


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--prompt-file", required=True)
    parser.add_argument("--log-file", default="")
    parser.add_argument("--trace-file", default="")
    parser.add_argument("--jsonl-file", default="")
    parser.add_argument("--timeout", type=int, default=3600)
    parser.add_argument("--goose-bin", default=os.environ.get("GOOSE_BIN", "goose"))
    parser.add_argument("--provider", default=os.environ.get("GOOSE_PROVIDER", ""))
    parser.add_argument("--model", default=os.environ.get("GOOSE_MODEL", ""))
    parser.add_argument("--cwd", default=os.getcwd())
    parser.add_argument("--search-paths", default="")
    parser.add_argument(
        "--patch-done-file",
        default="",
        help="Host path the agent writes solution.patch to; stable file completes the turn.",
    )
    parser.add_argument(
        "--patch-stable-seconds",
        type=int,
        default=20,
        help="Seconds patch file must remain unchanged before treating agent as done.",
    )
    args = parser.parse_args()

    prompt = open(args.prompt_file, encoding="utf-8").read()
    trace_file = args.trace_file or (args.log_file.replace(".log", ".trace.log") if args.log_file else "")
    jsonl_file = args.jsonl_file or (args.log_file.replace(".log", ".acp.jsonl") if args.log_file else "")
    trace = TraceWriter(args.log_file, trace_file, jsonl_file)

    child_env = os.environ.copy()
    for key in list(child_env):
        if key.upper().startswith("GOOSE_"):
            child_env.pop(key, None)
    child_env.update(
        {
            "PATH": DEFAULT_PATH,
            "GOOSE_BIN": args.goose_bin,
            "GOOSE_ACP_SCHEDULER_DISABLED": "true",
            "GOOSE_TELEMETRY_ENABLED": "false",
            "GOOSE_DISABLE_KEYRING": "true",
        }
    )
    if args.provider:
        child_env["GOOSE_PROVIDER"] = args.provider
    effective_model = pinned_cursor_model(args.provider, args.model)
    if effective_model:
        child_env["GOOSE_MODEL"] = effective_model
    search_paths = args.search_paths or os.environ.get("GOOSE_SEARCH_PATHS", "")
    if search_paths:
        child_env["GOOSE_SEARCH_PATHS"] = search_paths

    proc = subprocess.Popen(
        [args.goose_bin, "acp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=child_env,
        bufsize=0,
    )
    assert proc.stdin and proc.stdout

    stderr_lines: list[str] = []
    request_methods: dict[int, str] = {}
    dispatcher = AcpDispatcher(trace, request_methods)

    def read_stderr() -> None:
        for raw in iter(proc.stderr.readline, b""):
            if not raw:
                break
            line = raw.decode(errors="replace")
            stderr_lines.append(line)
            trace.write_human(f"[{ts()}] stderr: {line.rstrip()}")

    threading.Thread(target=dispatcher.read_stdout, args=(proc.stdout,), daemon=True).start()
    threading.Thread(target=read_stderr, daemon=True).start()

    seq = 0

    def send(method: str, params: dict[str, Any] | None = None) -> int:
        nonlocal seq
        seq += 1
        msg: dict[str, Any] = {"jsonrpc": "2.0", "id": seq, "method": method}
        if params is not None:
            msg["params"] = params
        proc.stdin.write((json.dumps(msg) + "\n").encode())
        proc.stdin.flush()
        request_methods[seq] = method
        trace.write_json({"direction": "send", "ts": ts(), **msg})
        dispatcher.note_activity()
        return seq

    def wait_result(req_id: int, timeout: float) -> dict[str, Any]:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if dispatcher.has_response(req_id):
                result = dispatcher.pop_response(req_id)
                assert result is not None
                if result.get("error"):
                    raise RuntimeError(json.dumps(result["error"]))
                return result.get("result") or {}
            time.sleep(0.05)
        raise TimeoutError(f"timeout waiting for response {req_id}")

    def patch_stable() -> bool:
        if not args.patch_done_file:
            return False
        path = os.path.abspath(args.patch_done_file)
        if not os.path.isfile(path) or os.path.getsize(path) == 0:
            return False
        age = time.time() - os.path.getmtime(path)
        return age >= max(1, args.patch_stable_seconds)

    send(
        "initialize",
        {
            "protocolVersion": 1,
            "clientCapabilities": {"_meta": {"parameterizedModelPicker": True}},
            "clientInfo": {"name": "goose-recorded-pilot", "version": "0.3"},
        },
    )
    wait_result(1, timeout=180)

    send(
        "session/new",
        {
            "cwd": args.cwd,
            "mcpServers": {},
            "systemPrompt": "You are Goose running an Active-SWE proactive bug-fix task.",
        },
    )
    session = wait_result(2, timeout=180)
    session_id = session.get("sessionId") or session.get("session_id")
    if not session_id:
        raise RuntimeError(f"session/new missing sessionId: {session}")

    trace.write_human(
        f"[{ts()}] session {session_id} provider={args.provider!r} model={effective_model!r}"
    )

    if args.provider:
        provider_req = send(
            "session/set_config_option",
            {"sessionId": session_id, "configId": "provider", "value": args.provider},
        )
        wait_result(provider_req, timeout=60)
    if effective_model:
        model_req = send(
            "session/set_config_option",
            {"sessionId": session_id, "configId": "model", "value": effective_model},
        )
        wait_result(model_req, timeout=60)
        if (
            args.provider in CURSOR_BILLING_PROVIDERS
            and effective_model == COMPOSER_REGULAR_MODEL
        ):
            fast_req = send(
                "session/set_config_option",
                {"sessionId": session_id, "configId": "fast", "value": "false"},
            )
            wait_result(fast_req, timeout=60)

    prompt_id = send(
        "session/prompt",
        {
            "sessionId": session_id,
            "prompt": [{"type": "text", "text": prompt}],
        },
    )

    deadline = time.time() + args.timeout
    done = False
    patch_done_reason = ""
    while time.time() < deadline and not done:
        if dispatcher.prompt_done.is_set() or dispatcher.session_ended.is_set():
            done = True
            break
        if dispatcher.has_response(prompt_id):
            msg = dispatcher.pop_response(prompt_id)
            assert msg is not None
            if msg.get("error"):
                raise RuntimeError(json.dumps(msg["error"]))
            stop = (msg.get("result") or {}).get("stopReason")
            if stop in PROMPT_STOP_REASONS:
                done = True
                break
        if patch_stable():
            patch_done_reason = "patch_stable"
            trace.write_human(
                f"[{ts()}] patch file stable for {args.patch_stable_seconds}s, completing"
            )
            done = True
            break
        if proc.poll() is not None and not dispatcher.raw_stdout:
            trace.write_human(f"[{ts()}] goose acp exited (code {proc.returncode})")
            break
        time.sleep(0.2)

    time.sleep(0.5)
    dispatcher.drain_lines()

    if not done:
        trace.write_human(f"\n[{ts()}] [TIMEOUT after {args.timeout}s]\n")
        exit_code = 124
    elif patch_done_reason:
        exit_code = 0
    else:
        exit_code = 0

    try:
        proc.terminate()
        proc.wait(timeout=10)
    except Exception:
        proc.kill()

    if stderr_lines and args.log_file:
        with open(args.log_file, "a", encoding="utf-8") as fh:
            fh.write("\n--- stderr ---\n")
            fh.write("".join(stderr_lines))

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())

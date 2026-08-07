"""Fixed-destination Unix-socket tunnel for model API traffic.

The tunnel copies bytes in both directions.  It does not parse HTTP, inspect
credentials, follow redirects, or add retries, so the model client retains its
normal TLS, streaming, error, and retry semantics.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import stat
import threading
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit


def parse_upstream_url(url: str) -> tuple[str, int]:
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("upstream URL scheme must be HTTP or HTTPS")
    if not parsed.hostname:
        raise ValueError("upstream URL must contain a hostname")
    if parsed.username or parsed.password:
        raise ValueError("credentials must not be embedded in the upstream URL")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("upstream URL contains an invalid port") from exc
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    return parsed.hostname, port


class AuditLog:
    """Append metadata-only events without paths, endpoints, or payload data."""

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.Lock()
        if path:
            Path(path).parent.mkdir(parents=True, exist_ok=True)

    def write(self, event: str, *, error_category: str = "") -> None:
        if not self.path:
            return
        record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event,
        }
        if error_category:
            record["error_category"] = error_category
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as stream:
                stream.write(line + "\n")


def copy_stream(source: socket.socket, destination: socket.socket) -> None:
    try:
        while True:
            data = source.recv(1024 * 1024)
            if not data:
                break
            destination.sendall(data)
    except (BrokenPipeError, ConnectionResetError, OSError):
        pass
    finally:
        try:
            destination.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def handle_connection(
    client: socket.socket,
    upstream_host: str,
    upstream_port: int,
    connect_timeout: float,
    audit: AuditLog,
) -> None:
    upstream: socket.socket | None = None
    try:
        upstream = socket.create_connection(
            (upstream_host, upstream_port), timeout=connect_timeout
        )
        upstream.settimeout(None)
        client.settimeout(None)
        audit.write("connection_opened")
        reverse = threading.Thread(
            target=copy_stream, args=(upstream, client), daemon=True
        )
        reverse.start()
        copy_stream(client, upstream)
        reverse.join()
        audit.write("connection_closed")
    except OSError as exc:
        audit.write(
            "upstream_connect_failed", error_category=type(exc).__name__
        )
    finally:
        try:
            client.close()
        except OSError:
            pass
        if upstream is not None:
            try:
                upstream.close()
            except OSError:
                pass


def prepare_socket_path(path: str) -> None:
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(info.st_mode):
        raise RuntimeError("refusing to replace a non-socket tunnel path")
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        probe.settimeout(0.2)
        probe.connect(path)
    except OSError:
        os.unlink(path)
    else:
        raise RuntimeError("another API tunnel is already listening")
    finally:
        probe.close()


def serve(args: argparse.Namespace) -> int:
    upstream_host, upstream_port = parse_upstream_url(args.upstream_url)
    socket_path = os.path.abspath(args.socket)
    prepare_socket_path(socket_path)

    audit = AuditLog(args.audit_log)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stop = threading.Event()

    def request_stop(_signum: int, _frame: object) -> None:
        stop.set()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)

    try:
        server.bind(socket_path)
        os.chmod(socket_path, args.socket_mode)
        server.listen(args.backlog)
        server.settimeout(0.5)
        if args.ready_file:
            ready_path = Path(args.ready_file)
            ready_path.parent.mkdir(parents=True, exist_ok=True)
            ready_path.write_text('{"ready":true}\n', encoding="utf-8")
        audit.write("tunnel_started")
        while not stop.is_set():
            try:
                client, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                if stop.is_set():
                    break
                raise
            worker = threading.Thread(
                target=handle_connection,
                args=(
                    client,
                    upstream_host,
                    upstream_port,
                    args.connect_timeout,
                    audit,
                ),
                daemon=True,
            )
            worker.start()
    finally:
        audit.write("tunnel_stopped")
        server.close()
        try:
            os.unlink(socket_path)
        except FileNotFoundError:
            pass
        if args.ready_file:
            try:
                os.unlink(args.ready_file)
            except FileNotFoundError:
                pass
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Expose one fixed model API endpoint through a Unix socket"
    )
    parser.add_argument("--socket", required=True, help="Unix socket to create")
    parser.add_argument(
        "--upstream-url",
        required=True,
        help="Model API base URL; only its exact hostname and port are reachable",
    )
    parser.add_argument("--audit-log", default="", help="Metadata-only JSONL log")
    parser.add_argument("--ready-file", default="", help="Atomic startup marker")
    parser.add_argument("--backlog", type=int, default=256)
    parser.add_argument("--connect-timeout", type=float, default=30.0)
    parser.add_argument(
        "--socket-mode",
        type=lambda value: int(value, 8),
        default=0o600,
        help="Unix socket mode in octal (default: 600)",
    )
    args = parser.parse_args()
    if not 1 <= args.backlog <= 4096:
        parser.error("--backlog must be between 1 and 4096")
    if args.connect_timeout <= 0:
        parser.error("--connect-timeout must be positive")
    try:
        return serve(args)
    except (RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

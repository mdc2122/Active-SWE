"""Validation and relative protocol names for Recorded/Potential API isolation."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from .container_paths import TUNNEL_BRIDGE, TUNNEL_SOCKET, image_architecture


BUNDLED_BRIDGE_NAME = "active-swe-api-socket-bridge"


@dataclass(frozen=True)
class ApiTunnelConfig:
    socket_path: str
    bridge_path: str
    api_hostname: str
    api_port: int


def resolve_api_tunnel(
    base_url: str, socket_path: str, bridge_path: str
) -> ApiTunnelConfig | None:
    """Validate one optional, fixed-destination model API tunnel."""
    if not socket_path and not bridge_path:
        return None
    if not socket_path or not bridge_path:
        raise ValueError(
            "--api-tunnel-socket and --api-tunnel-bridge must be provided together"
        )

    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(
            "--base-url must be an absolute HTTP(S) URL when a tunnel is used"
        )
    if parsed.username or parsed.password:
        raise ValueError("--base-url must not contain embedded credentials")
    hostname = parsed.hostname
    if ":" in hostname:
        raise ValueError("IPv6 API hostnames are not supported by this tunnel")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("--base-url contains an invalid port") from exc
    if port is None:
        port = 443 if parsed.scheme == "https" else 80

    resolved_socket = os.path.abspath(os.path.expanduser(socket_path))
    resolved_bridge = os.path.abspath(os.path.expanduser(bridge_path))
    try:
        socket_mode = os.stat(resolved_socket).st_mode
    except FileNotFoundError as exc:
        raise ValueError("API tunnel socket was not found") from exc
    if not stat.S_ISSOCK(socket_mode):
        raise ValueError("API tunnel socket path is not a Unix socket")
    if os.path.isfile(resolved_bridge):
        if not os.access(resolved_bridge, os.X_OK):
            raise ValueError("API tunnel bridge is not executable")
    elif not os.path.isdir(resolved_bridge):
        raise ValueError("API tunnel bridge file or bundle directory was not found")
    return ApiTunnelConfig(
        socket_path=resolved_socket,
        bridge_path=resolved_bridge,
        api_hostname=hostname,
        api_port=port,
    )


def select_api_tunnel_bridge(
    config: ApiTunnelConfig, image: str
) -> ApiTunnelConfig:
    """Select the bundled Linux bridge matching the task image architecture."""
    if os.path.isfile(config.bridge_path):
        return config

    architecture = image_architecture(image)
    bundle_root = os.path.realpath(config.bridge_path)
    selected = os.path.realpath(
        os.path.join(
            bundle_root,
            f"linux-{architecture}",
            BUNDLED_BRIDGE_NAME,
        )
    )
    if os.path.commonpath([bundle_root, selected]) != bundle_root:
        raise RuntimeError("API tunnel bridge path escapes its bundle directory")
    if not os.path.isfile(selected) or not os.access(selected, os.X_OK):
        raise RuntimeError(f"no bundled API tunnel bridge for linux-{architecture}")
    return replace(config, bridge_path=selected)


__all__ = [
    "ApiTunnelConfig",
    "TUNNEL_BRIDGE",
    "TUNNEL_SOCKET",
    "resolve_api_tunnel",
    "select_api_tunnel_bridge",
]

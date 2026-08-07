# Recorded/Potential model API network isolation

Recorded and Potential need a model API while task containers must not reach
source hosts, search engines, package registries, or other external services.
Both stages therefore run with Docker `--network none` and use one
fixed-destination tunnel:

```text
Claude Code in a network-disabled task container
  -> container loopback bridge
  -> read-only mounted Unix socket
  -> host byte tunnel
  -> configured API hostname and port only
```

The host tunnel copies bytes without parsing HTTP. TLS stays end-to-end
between Claude Code and the configured API. The tunnel does not inspect
headers or bodies, follow redirects, retry requests, transform responses, or
select an alternate destination. HTTP/2, streaming responses, status codes,
connection resets, and client retry behavior therefore retain direct transport
semantics.

Because TLS is not terminated, the boundary fixes the upstream hostname and
port rather than an HTTP path. A second domain has no route from the task
container. Enforcing paths on the same hostname would require a separately
reviewed application-aware gateway.

## Defense in depth

- `active_swe/claude_disallowed_tools.txt` denies WebSearch, WebFetch, common
  network clients, and Git history or network commands.
- Recorded and Potential prompts prohibit external lookups and repository
  history, issue, pull-request, commit, or upstream-source lookup.
- Original Git history is replaced with one clean worktree commit before the
  generation agent starts.
- Oracle and before/after evaluation receive no model credential and remain
  network-disabled.

Command-name policy and prompts are supporting controls. The Docker network
mode plus fixed hostname and port are the hard egress boundary.

## Judge boundary

Judge is not covered by the Recorded/Potential isolation policy. It retains the existing
host-network behavior and does not receive the generation command policy.
Judge networking must never be used as an automatic fallback for a Recorded
or Potential tunnel failure.

## Operation

The controller is the normal entry point. It selects the bundled static bridge
matching each task image architecture, starts the host tunnel for Recorded/Potential
generation, forwards signals, and removes its runtime socket and temporary
state when the wrapped command exits:

The bridge executes inside a Linux task container. Native Linux is the tested
host environment; Windows should use WSL2, and native macOS Docker Desktop
Unix-socket mounting is not currently verified.

```bash
python -m active_swe.run_evaluation \
  --model "$MODEL" \
  --base-url "$BASE_URL" \
  --api-key-env MODEL_API_KEY
```

For stage-level diagnosis, invoke the wrapper directly:

```bash
bash scripts/with_api_tunnel.sh -- python -m active_swe.run_recorded \
  --input runs/input.jsonl --output runs/recorded.jsonl \
  --workdir runs/work/recorded --model "$MODEL"
```

The explicit unrestricted Recorded/Potential networking switch is a debugging escape hatch. It is
not an official evaluation mode and the controller never selects it as a
fallback.

## Components

| File | Responsibility |
| --- | --- |
| `scripts/api_egress_tunnel.py` | Fixed-destination host Unix-socket-to-TCP byte tunnel |
| `scripts/api_socket_bridge.go` | Container loopback-to-Unix byte bridge |
| `active_swe/bin/` | Bundled static bridges for Linux amd64 and arm64 task images |
| `scripts/with_api_tunnel.sh` | Tunnel lifecycle and signal forwarding |
| `active_swe/api_tunnel.py` | Destination and socket/bridge configuration validation |
| `active_swe/run_recorded.py` | Recorded mounts and bridge lifecycle |
| `active_swe/run_potential.py` | Potential mounts and bridge lifecycle |
| `active_swe/git_policy.py` | Fail-closed command-policy loading |

## Audit data

The optional tunnel audit records timestamps, connection outcomes, and byte
counts only. It never records the destination, filesystem paths, headers,
credentials, prompts, or payloads. Ready-state data contains only a readiness
boolean. Keep these runtime artifacts under the selected relative run root.

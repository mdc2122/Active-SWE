# Bundled API socket bridges

These static Linux executables are built with Go 1.19.13 from
`scripts/api_socket_bridge.go`. They run inside benchmark task containers, so
selection follows the Docker image architecture rather than the host operating
system or CPU architecture.

The runner supports `linux-amd64` and `linux-arm64`. To rebuild either binary,
install Go and set `GOARCH`, for example:

```bash
GOARCH=arm64 bash scripts/build_api_socket_bridge.sh \
  active_swe/bin/linux-arm64/active-swe-api-socket-bridge
```

Builds use `CGO_ENABLED=0`, `-trimpath`, and stripped linker output.
See `THIRD_PARTY_NOTICES.md` for the Go standard-library license notice.

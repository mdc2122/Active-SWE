# Active-SWE Environment Setup

This part prepares the evaluation environment. It does not run Recorded,
Potential, or Judge.

## Required Preparation

1. Locate the project root; if unavailable, clone
   `https://github.com/XLearning-SCU/Active-SWE` into a new relative workspace.
   Reuse an existing checkout without pulling or overwriting it; never clone
   over a non-empty path.
2. Check the standard local Docker CLI and daemon. Do not configure a special
   runtime, registry rewrite, mirror, or fallback. Native Linux is tested;
   Windows should use WSL2, and native macOS Docker Desktop support is not
   verified for the required Unix-socket mount.
3. Verify that the bundled Recorded/Potential bridge supports the selected task image
   architecture. The bridge is implemented in Go but prebuilt, so users do not
   need Go or a local build.
4. Check for Claude Code; if unavailable, install it below `./.tools/claude`.
5. Check `config/evaluation.json`; when absent, copy
   `config/evaluation.example.json`. It defines one evaluation task with an ID,
   input path and limit, output root, image-pull concurrency, one or more
   evaluation models, and one fixed judge. Use separate task JSON files for
   separate runs.
6. Check `config/.env`; when a referenced variable is absent from both that file
   and the host environment, ask the user to populate it without sending the
   value in chat. Set permission `0600`; host variables take precedence.
   When the user supplies an existing task JSON and dotenv file, use them
   through `--config` and `--env-file`.
7. Download the selected public configuration from
   `https://huggingface.co/datasets/XLearning-SCU/Active-SWE` to
   `data/Active-SWE.parquet` and convert it to `data/Active-SWE.jsonl`.
8. Materialize and validate the exact run input below
   `<output.root>/<id>/<timestamp>/inputs/`.
9. Pull exactly the Docker images referenced by the selected rows, validate
   their declared working directories and architectures, and inspect
   `<output.root>/<id>/<timestamp>/traces/preflight/docker_images.json`.
   `input.limit` controls the default row set; `--limit N` is a one-run
   override. Only images referenced by the materialized rows are pulled.

Start from the tracked Claude examples:

```bash
cp config/evaluation.example.json config/evaluation.json
cp config/.env.example config/.env
chmod 600 config/.env
```

Keep evaluation model IDs unique. Use repeated `--only-model ID` options for a
subset without editing the task file. Judge must not reuse the current
evaluation model.

Use `api_key_file` instead of `api_key_env` when the user selects a key file.
For `api_key_env`, store its value only in the copied `config/.env`.

Read API keys from project-local `config/.env`, an existing host environment
variable, a user-provided local key file, or hidden terminal input. Hidden input
is available only when the user launches the controller directly in an
interactive terminal. Never place a key value in chat, `models.json`, a command
line, dataset, log, generated model configuration, or result artifact.

`TOOLS_DIR` or `--tools-dir` must name the directory containing the executable
`claude` or `claude.exe`. Project-local tools use `./.tools`.

## Runtime Policy

- Image pulls happen during host-side preflight. An image is not itself online
  or offline; the network mode is selected when a container is created.
- Recorded and Potential generation use Docker `--network none`.
- Their only model egress is the bundled Unix-socket bridge and
  byte-transparent tunnel to the single configured API destination.
- WebSearch, WebFetch, general network clients, and Git history or network
  commands are denied by `active_swe/claude_disallowed_tools.txt`.
- Original Git history is removed before Recorded or Potential generation and
  replaced with one clean worktree commit.
- Recorded oracle evaluation and Potential before/after evaluation receive no
  model credentials and remain network-disabled.
- Judge has a separate networking setting, retains host-network access, and
  uses the image worktree without the generation command policy.
- The unrestricted Recorded/Potential debug escape hatch must be explicit; it is not an
  official evaluation mode.

## Entry Point

```bash
python -m active_swe.run_evaluation \
  --config config/evaluation.json
```

After setup completes, continue with `EVALUATION.md`.

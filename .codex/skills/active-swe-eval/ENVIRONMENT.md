# Active-SWE Environment Setup With Codex

Codex owns host-side preparation. Claude Code remains the fixed executor in
benchmark task containers.

## Required Preparation

1. Locate the project root; otherwise clone
   `https://github.com/XLearning-SCU/Active-SWE.git` into a new relative
   workspace. Reuse an existing checkout without pulling or overwriting it;
   never clone over a non-empty path.
2. Check the standard local Docker CLI and daemon. Do not configure a special
   runtime, registry rewrite, mirror, or fallback. Native Linux is tested;
   Windows should use WSL2, and native macOS Docker Desktop support is not
   verified for the required Unix-socket mount.
3. Verify that the bundled Recorded/Potential bridge supports the selected task image
   architecture. The bridge is implemented in Go but prebuilt, so users do not
   need Go or a local build.
4. Locate Claude Code or install it under `./.tools/claude`.
5. Check `config/evaluation.json`; if absent, copy
   `config/evaluation.example.json`. It defines one evaluation task with an ID,
   input path and limit, output root, image-pull concurrency, one or more
   evaluation models, and one fixed judge. Keep separate tasks as separate JSON
   files.
6. Check `config/.env`; if a referenced variable is absent from both that file
   and the host environment, ask the user to populate it without sending the
   value in chat. Set permission `0600`; host variables take precedence.
   If the user supplies an existing task JSON and dotenv file, use them with
   `--config` and `--env-file`.
7. Download the selected public configuration from
   `https://huggingface.co/datasets/XLearning-SCU/Active-SWE` to
   `data/Active-SWE.parquet` and convert it to `data/Active-SWE.jsonl`.
8. Materialize and validate the input below
   `<output.root>/<id>/<timestamp>/inputs/`, then pull exactly the Docker images
   referenced by those rows. Check the generated image metadata report before
   running stages. `input.limit` controls the default row set; `--limit N` is a
   one-run override.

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

Keep credential files permission-restricted. Never put a credential value in
chat, `models.json`, a command line, dataset, log, prompt, generated model
configuration, or result artifact.

`TOOLS_DIR` or `--tools-dir` must name the directory containing `claude` or
`claude.exe`. Project-local tools use `./.tools`.

## Default Limits

```text
concurrency:             4   # fallback for a model without a config value
input.limit:             0
execution.image_pull_concurrency: 4
max_turns:               300   # per task
claude_timeout_seconds:  5400  # per task, 90 minutes
keep_original_git:       0
pull_during_stage:       0
resume:                  0
```

## Runtime Policy

- Image pulls are host-side daemon operations performed before task containers;
  network isolation is assigned when each container is created.
- Recorded and Potential containers use Docker `--network none`.
- Their model calls traverse only the bundled Unix-socket bridge and
  byte-transparent tunnel to the single configured API destination.
- Their command policy denies WebSearch, WebFetch, general network clients,
  and Git history or network operations.
- Original Git history is sanitized before Claude Code starts.
- Recorded oracle and Potential before/after execution receive no model
  credential and remain network-disabled.
- Judge retains the existing host-network behavior, uses the image worktree
  unchanged, and does not receive the generation command policy.
- Unrestricted Recorded/Potential networking is an explicit debugging escape hatch, not
  an official evaluation mode.

After preparation, follow `EVALUATION.md`.

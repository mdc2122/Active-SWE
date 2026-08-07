# Active-SWE Evaluation

Use the same paper protocol as the Claude Code skill:

```text
Recorded generation and recorded-bug evaluation
-> Potential test generation and before/after F2P validation
-> Judge
-> LR, LP, Resolved, Count, TV, Revealed
```

Codex prepares the host environment and orchestrates the run. Claude Code is
the fixed executor inside task containers for all three stages.

```text
<output.root>/<id>/<timestamp>/inputs/input.jsonl
<output.root>/<id>/<timestamp>/traces/preflight/docker_images.json
<output.root>/<id>/<timestamp>/results/summary.json
<output.root>/<id>/<timestamp>/results/<model-id>/run.log
<output.root>/<id>/<timestamp>/results/<model-id>/full/recorded.jsonl
<output.root>/<id>/<timestamp>/results/<model-id>/full/potential.jsonl
<output.root>/<id>/<timestamp>/results/<model-id>/full/judge.jsonl
<output.root>/<id>/<timestamp>/results/<model-id>/full/metrics.json
<output.root>/<id>/<timestamp>/traces/<model-id>/full/
```

Recorded and Potential containers use Docker `--network none`. Their model
calls can reach only the configured fixed destination through the bundled API
tunnel; their command policy denies other network and Git history operations.
Judge is outside that isolation boundary, retains host-network behavior, and
does not receive the generation command policy.

Run the bundled controller from the project root after completing
`ENVIRONMENT.md`:

```bash
python -m active_swe.run_evaluation \
  --config config/evaluation.json
```

The controller runs evaluation models sequentially; Recorded and Potential use
that model, while Judge always uses the one selected judge. A model without a
`concurrency` value uses 4. The task config controls input, output root, row
limit, and image-pull concurrency. Other frozen defaults are maximum 300
turns, a 5,400-second Claude timeout, no original Git history, no image pull
during stage execution, and no resume. `metrics.json` is the authoritative
metric artifact. Report locations relative to the run root.
Use repeated `--only-model ID` options when only a configured subset should run.
Use `--limit N` only as a one-run override; the materialized input also defines
the exact image-pull set. Use `--env-file PATH` for an existing dotenv file
outside the project default.

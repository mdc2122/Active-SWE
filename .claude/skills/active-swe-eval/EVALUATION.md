# Active-SWE Evaluation

Run the paper protocol after the environment is ready:

```text
Recorded generation and recorded-bug evaluation
-> Potential test generation and before/after F2P validation
-> Judge
-> LR, LP, Resolved, Count, TV, Revealed
```

## Stage Boundaries

- Recorded generates a code patch and evaluates it against recorded tests.
- Potential generates a test patch from the Recorded code patch and checks
  F2P behavior before and after applying that patch.
- Recorded and Potential containers are network-disabled. Their model calls
  traverse only the fixed-destination API tunnel, and their command policy
  denies other network and Git history operations.
- Recorded oracle evaluation and Potential before/after evaluation receive no
  model credentials.
- Judge validates the evidence connecting potential bugs and F2P tests. It is
  outside the Recorded/Potential isolation boundary, retains host-network behavior, and
  does not receive the generation command policy.

## Result Locations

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

`metrics.json` is the authoritative metric artifact. Keep all reported
locations relative to the run root.

## Run

```bash
python -m active_swe.run_evaluation \
  --config config/evaluation.json
```

The controller runs evaluation models sequentially; Recorded and Potential use
that model, while Judge always uses the one selected judge. A model without a
`concurrency` value uses 4. The task config controls input, output root, row
limit, and image-pull concurrency. Other frozen defaults are maximum 300
turns, a 5,400-second Claude timeout, no original Git history, no image pull
during stage execution, and no resume. Add overrides only when the user
explicitly requests them.
Use repeated `--only-model ID` options when only a configured subset should run.
Use `--limit N` only as a one-run override; the resulting input file also
defines the complete image-pull set. Use `--env-file PATH` when credentials belong to
an existing dotenv file outside the project default.

# OMP-Harness Active-SWE Benchmark — 2026-09-06

All runs on this machine (MacBook Pro, Docker via colima). Input: the 10-task
`morley-pilot/20260821_220436` set (pylint trio + 6 django + xarray) unless noted.
Harness scripts: `scripts/{omp,codex,claude}_recorded_pilot.py` (same Docker
containers, prompt wrapper, and eval as `prime_recorded_pilot.py`).

## Model scoreboard (unique tasks resolved)

| Model | Harness | Score | Signature |
|---|---|---|---|
| composer-2.5 | omp (+retry) | 3/7 | only `5417` solver; never silent (11/11 patches) |
| composer-2.5 | prime-agent | 3/3 trio, 3/10 full | prior best; harness ≈ omp |
| gpt-6-astra low | omp | 2/5 | best efficiency; 2 cross-harness dupes |
| gpt-6-astra low | codex CLI | 2/5 (same 2) | harness-independent |
| muse-spark-1.3 xhigh | omp | 2/4 | converts with time (buzzer-beater `6577`) |
| gemini-3.8-flash high | omp | 2/5 | converts with time |
| grok-4.6 xhigh | omp | 1/3 | slow; blanks silently at any cap |
| deepseek-v4.1-flash high | omp | 1/3 | slow/verbose (2372s); `4010` only, `6577` blank |
| fable-5.1 low | claude code | 0/3 | same wall, same places |
| qwen-3.8-27B local | omp | 0/4 | 3×900s timeouts; too slow for any cap |
| deepseek-v4-pro high | omp | 1/3 | trio 2448s; `4010`-class convert, `5417` still composer-only |
| opus-5 high | prime (Aug 26) | 0/1 | 334s timeout mid-sentence on `5417` |
| gpt-5.6-luna-max | dsh/goose (Aug 22) | 0/10 / 1/2 / 1/3 | never retested fairly |

## Task difficulty (all harnesses, all time)

- Solvable: `4010`, `6577`, `17236` — fall to several models with room.
- Composer-only: `5417` — solved by composer 4×, by nothing else (muse/gemini/grok 0/2 each).
- Structurally hard: `14602` **0/22+**, `14372` **0/9+** — quarantined, likely task-side.

## Failure taxonomy

1. **Timeout/silence** (`no_patch_gen`) — modal outcome for muse/gemini/grok/qwen at
   240s caps. Fair 900s clocks converted half the field. Never happens to composer.
2. **Regression** — `14602` pattern: F2P still fails + P2P breaks (110-line spray).
3. **Wrong-layer** — `17236` pattern: clean patch, wrong place. Only class passive
   review ever fixed (1 save in 5 advisor attempts).
4. **Partial** — `14372` pattern: filename half done, 9 FileField tests missed.
5. **Flake** — `4010` pattern: 1-in-3 attempts resolve; sampling game.

## Interventions tested

- **Eval-feedback retry** (`retry_failed` in omp pilot): 2/4, both resolved ON retry
  (`4010`, `17236`). Converts flake + wrong-layer; fails structurally-hard.
  Verdict: highest value, adopt as failure-path.
- **Passive advisor** (GLM-5.3-max, then astra-low): 1 save in 6 attempts
  (`17236` via GLM), ~3× time cost. Adopt gated, never default-on.
- **Best-of-N implication**: `4010`'s 1-in-3 rate + composer's speed makes two
  samples + test-selection cheaper than one advisor run.

## Key methodological finding

The 240s/task cap was executing slow models mid-thought and hiding half the
field. Apparent 0/4s became 2/4s (gemini, muse) and 0/3→1/3 (grok) at 900s.
Always separate speed from capability before ranking.

## Configurations added (this repo)

- `scripts/omp_recorded_pilot.py` — `--thinking`, `--advisor`, `--max-time`,
  `retry_failed` support.
- `scripts/codex_recorded_pilot.py` — isolated `CODEX_HOME=.codex-astra`
  (cliproxy `responses` API; codex dropped `chat` wire).
- `scripts/claude_recorded_pilot.py` — isolated `.claude-fable/settings.json`
  (`--bare`, `bypassPermissions`, thinking budget 8k).
- `config/omp-pilot-*.json`, `config/codex-pilot-astra-5m.json`,
  `config/claude-pilot-fable-15m.json`.
- `config/omp-pilot-dsv41flash-900s.json` (2026-09-10) — dsv41-flash high via
  cliproxy, pylint trio, 900s/task cap, 2400s model budget; result 1/3.
- Machine-side (not committed): `~/.omp/agent/models.yml` gained
  `mlxserve-qwen38-cliproxy`, `gpt6astra-cliproxy` providers;
  `modelRoles.advisor` reverted to `zai-glm53-cliproxy/zai-glm53-max:high`.

## Operating recommendations (brownfield)

1. Cap run scope/wall-clock; checkpoint to files; fresh contexts per phase.
2. Firewall experiments from production schedulers; one explicit SHIP gate.
3. Encode learned rules as executable vetoes, not prose.
4. Freeze gold fixtures in every experiment; best-of-N before conclusions.
5. TTL or delete stale signals. xhigh for adjudication only, never orchestration.
6. Workhorse: composer-2.5 via omp, 300s caps, eval-retry on failure;
   astra-low as second sample. Thinking low/medium default.

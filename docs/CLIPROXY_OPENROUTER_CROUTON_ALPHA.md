# Crouton Alpha (OpenRouter) via cliproxy — Active-SWE pilot

[Crouton Alpha](https://openrouter.ai/stealth/crouton-alpha) is invoked through OpenRouter as model id **`stealth/crouton-alpha`**. This repo’s pilots talk to OpenRouter **only** through your **cliproxy** gateway on the LAN (same pattern as Ox Alpha).

## 1. cliproxy (studio1 / homelab)

Under the existing `openai-compatibility` entry named `openrouter`, add an alias so clients send `model: or-crouton-alpha` and cliproxy forwards to OpenRouter as `stealth/crouton-alpha`:

```yaml
- name: openrouter
  base-url: https://openrouter.ai/api/v1
  api-key-entries:
  - api-key: YOUR_OPENROUTER_KEY
  models:
  # …existing aliases…
  - name: stealth/crouton-alpha
    alias: or-crouton-alpha
```

Reload or restart cliproxy after editing `config.yaml`.

Sanitized reference layout (more providers): see `~/cliproxy-homelab/config/config.example.yaml` in this environment.

## 2. OMP (`~/.omp/agent/models.yml`)

Add a **provider** that points at your cliproxy base URL (same host/port as other `*-cliproxy` blocks, e.g. `http://100.69.240.64:8317/v1`) and a **model** id matching the cliproxy alias:

```yaml
  openrouter-crouton-alpha-cliproxy:
    baseUrl: http://YOUR_CLIPROXY_HOST:8317/v1
    api: openai-completions
    apiKey: CLIPROXY_KEY
    compat:
      supportsDeveloperRole: false
      supportsReasoningEffort: true
      supportsUsageInStreaming: false
    models:
      - id: or-crouton-alpha
        name: Crouton Alpha via OpenRouter (cliproxy)
        reasoning: true
        input:
          - text
          - image
        contextWindow: 1048576
        maxTokens: 131072
        thinkingLevelMap:
          "false": null
          minimal: null
          low: low
          medium: null
          high: high
          xhigh: null
          max: max
        cost:
          input: 0
          output: 0
          cacheRead: 0
          cacheWrite: 0
```

Ensure `CLIPROXY_KEY` is set in the environment (or matches your cliproxy `api-keys` config).

## 3. DSH (optional, `~/.dsh/settings.yaml`)

For `scripts/dsh_recorded_pilot.py`, add a provider block parallel to `openrouter-ox-alpha-cliproxy`:

```yaml
    openrouter-crouton-alpha-cliproxy:
      displayName: Crouton Alpha (OpenRouter) via cliproxy
      apiKeyEnv: CLIPROXY_KEY
      api: openai-completions
      baseURL: http://YOUR_CLIPROXY_HOST:8317/v1
      compat:
        supportsDeveloperRole: false
        supportsReasoningEffort: true
        supportsUsageInStreaming: false
        thinkingFormat: openrouter
      models:
        - id: or-crouton-alpha
          name: Crouton Alpha via OpenRouter (cliproxy)
          contextWindow: 1048576
          maxTokens: 131072
          reasoningEfforts:
            low: low
            high: high
            max: max
```

## 4. Run Active-SWE

- **OMP harness:** after the pilot input path exists (e.g. morley pilot JSONL):

  ```bash
  cd /path/to/Active-SWE
  python scripts/omp_recorded_pilot.py \
    --config config/omp-pilot-openrouter-crouton-alpha-900s.json
  ```

- **DSH harness:**

  ```bash
  python scripts/dsh_recorded_pilot.py \
    --config config/dsh-pilot-openrouter-crouton-alpha-operator-smoke.json
  ```

Configs use the pylint trio subset and generous caps; adjust `timeout_seconds` / `model_budget_seconds` and `only_instances` in the JSON files as needed.

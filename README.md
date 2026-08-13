<p align="center">
  <img src="docs/active-swe-logo.png" alt="Active-SWE logo" width="760">
</p>

<h1 align="center">Active-SWE</h1>

<p align="center">
  <strong>Benchmarking Coding Agents for Proactive Bug Fixing without Issue Reports</strong>
</p>

<p align="center">
  <a href="https://arxiv.org/abs/2608.04682"><img src="https://img.shields.io/badge/arXiv-2608.04682-b31b1b.svg" alt="Paper"></a>
  <a href="https://hbinli.github.io/Active-SWE/"><img src="https://img.shields.io/badge/Project-Page-2563eb.svg" alt="Project Page"></a>
  <a href="https://huggingface.co/datasets/XLearning-SCU/Active-SWE"><img src="https://img.shields.io/badge/%F0%9F%A4%97-Dataset-f4c430.svg" alt="Dataset"></a>
  <a href="https://app.notion.com/p/3b4ca29afea580f2b818db15433a672a?source=copy_link"><img src="https://img.shields.io/badge/English-Introduction-ff2442.svg" alt="English Introduction"></a>
  <a href="https://app.notion.com/p/Active-SWE-Benchmarking-Coding-Agents-for-Proactive-Bug-Fixing-Without-Issue-Reports-3b4ca29afea5801281d1e7ddc97ab927?source=copy_link"><img src="https://img.shields.io/badge/Chinese-Introduction-ff2442.svg" alt="Chinese Introduction"></a>
</p>

## 🔍 Overview

Active-SWE evaluates proactive bug-fixing by asking coding agents to inspect
repository snapshots and files pending review without instance-specific issue
reports. The benchmark contains 1,663 tasks across six bug categories and
eight programming languages.

> **中文概述**
>
> Active-SWE 是一个面向主动式软件缺陷修复的评测基准。它要求编码智能体在没有实例级 Issue 报告的情况下，主动检查仓库快照与待审文件、发现潜在缺陷并完成修复。基准共包含 1,663 个任务，覆盖六类缺陷和八种编程语言。参阅 [Chinese Introduction](https://www.xiaohongshu.com/discovery/item/6a73ff6700000000250072b9) 了解更多背景与解读。

![Active-SWE overview](docs/active-swe-overview.png)

The evaluation protocol has three stages:

1. **Recorded:** generate a code patch and evaluate recorded bugs.
2. **Potential:** generate tests and validate fail-to-pass behavior.
3. **Judge:** validate the evidence connecting potential bugs and tests.

| Suite | Total | Simple | Hard | Purpose |
| --- | ---: | ---: | ---: | --- |
| Active-SWE | 400 | 300 | 100 | Curated main benchmark |
| Active-SWE-Extend | 1,663 | 1,411 | 252 | Extended benchmark |

## ⚡ Get Started in One Line

Send this instruction to an agent with terminal and network access:

```text
Clone https://github.com/XLearning-SCU/Active-SWE if needed, then enter the repository and follow .codex/skills/active-swe-eval/SKILL.md for Codex or .claude/skills/active-swe-eval/SKILL.md for Claude Code to run the evaluation.
```

## 🛠️ Setup

Prerequisites:

- Python 3.9 or later
- A standard local Docker Engine and permission to run `docker`
- Claude Code (`claude` or `claude.exe`)
- An Anthropic-compatible model configuration and credential

The Recorded/Potential API socket bridge is implemented in Go and prebuilt for
Linux amd64 and arm64 task images; users do not need Go or a local bridge build.

The bridge runs inside the Linux task container, so the host may use another operating system. Host Unix-socket bind mounting is tested on native Linux; Windows users should run the workflow inside WSL2, while native macOS Docker Desktop support remains unverified.

Install from the project root:

```bash
python3 -m pip install .
```

Runtime-installed tools use `./.tools`. Evaluation task configuration uses
`./config/evaluation.json` plus `./config/.env`, public data uses `./data`, and
run artifacts use `./runs`. These project-local paths are ignored and are not
included in source or binary packages.

The bundled skills provide guided setup:

- `.claude/skills/active-swe-eval/` for Claude Code as host orchestrator
- `.codex/skills/active-swe-eval/` for Codex as host orchestrator

Invoke the local skill; it then guides the remaining setup and evaluation.

- Claude Code:
```text
/active-swe-eval Run an Active-SWE evaluation.
```
- Codex:
```text
 $active-swe-eval Run an Active-SWE evaluation.
```
## 🗂️ Data and images

The controller downloads the default public Parquet configuration from the
[Active-SWE dataset](https://huggingface.co/datasets/XLearning-SCU/Active-SWE)
and converts it to JSONL when needed:

```text
data/Active-SWE.parquet
data/Active-SWE.jsonl
```

The exact rows used by each run are copied to
`runs/<task-id>/<timestamp>/inputs/input.jsonl`, validated, and used to pull
only their referenced images. The controller also validates image architecture
and working directory before starting evaluation stages.

## ▶️ Run

Create a local evaluation task from the tracked example:

```bash
cp config/evaluation.example.json config/evaluation.json
cp config/.env.example config/.env
chmod 600 config/.env
```

The task JSON defines `input`, `output`, `execution`, one or more
`evaluation_models` for Recorded/Potential, and exactly one `judge_model` for
the Judge stage. Models run sequentially, with per-model concurrency.

The controller prepares data and images, selects the bridge matching each task
image, starts the fixed-destination tunnel, and runs the full protocol:

```bash
python -m active_swe.run_evaluation \
  --config config/evaluation.json
```

To run only part of a shared model list, repeat `--only-model` with config IDs:

```bash
python -m active_swe.run_evaluation \
  --config config/evaluation.json \
  --only-model claude-sonnet
```

After installation, `active-swe-eval` is the equivalent console command.
Credentials may come from `config/.env`, an existing host environment
variable, a permission-restricted key file, or hidden interactive input. API
key values are never accepted directly on the command line or in the task JSON.

The example selects the 400-row Active-SWE main configuration, image-pull
concurrency 4, and no row limit within that input. A model without `concurrency`
uses 4. Other frozen defaults are maximum 300 turns, a 5,400-second Claude
timeout, no original Git history, no image pull during stage execution, and no
resume.

Run artifacts are organized relative to the selected run root:

```text
runs/<task-id>/<timestamp>/
├── inputs/
│   └── input.jsonl
├── traces/
│   ├── preflight/
│   └── <model-id>/
└── results/
    ├── summary.json
    └── <model-id>/
        └── full/
            ├── recorded.jsonl
            ├── potential.jsonl
            ├── judge.jsonl
            └── metrics.json
```

`metrics.json` is the authoritative metric artifact.
`summary.json` also reports per-stage sample outcome counts. A controller status
of `ok` means the pipeline completed; inspect those counts for model-level
outcomes such as missing generated patches or Judge results.

## 🔒 Network and history isolation

Recorded and Potential task containers run with Docker `--network none`; model
traffic reaches one fixed API destination through the bundled Unix-socket
bridge. Their policy also denies general network and Git history operations.
Judge remains outside this boundary and retains host-network behavior.

See [Recorded/Potential network isolation](docs/RECORDED_POTENTIAL_NETWORK_ISOLATION.md) for the
trust boundary and operational details.

## 📊 Metrics

| Metric | Meaning |
| --- | --- |
| LR | Recall of recorded edits matched by predicted edits |
| LP | Precision of predicted edits matched to recorded edits |
| Resolved | Whether a predicted patch passes the reference tests |
| Count | Number of generated tests |
| TV | Whether each generated test exhibits F2P behavior |
| Revealed | Whether each revealed bug has Judge-validated F2P evidence |

## 💻 Resource requirements

Task images include language-specific build tools and can be large. Pull them
before evaluation and provide enough Docker storage, CPU, and memory for the
selected repositories. A full run can take hours depending on model latency,
test duration, and concurrency.

## 📝 Citation

If you use Active-SWE, please cite:

```bibtex
@article{li2026activeswe,
  title={Active-SWE: Benchmarking Coding Agents for Proactive Bug Fixing without Issue Reports},
  author={Li, Haobin and Deng, Ping and Qian, Weizhong and Jiang, Liang and Huang, Zhenyu and Yang, Mouxing and Peng, Xi},
  journal={arXiv preprint arXiv:2608.04682},
  year={2026}
}
```

## 🙏 Acknowledgements

Active-SWE draws inspiration from the data organization and evaluation design of [SWE-bench dataset](https://huggingface.co/datasets/SWE-bench/SWE-bench) and [SWE-bench source code](https://github.com/SWE-bench/SWE-bench).

## 📄 License

Active-SWE is distributed under the [Apache-2.0 License](LICENSE).

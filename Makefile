# Active-SWE developer utility targets.
#
# The public evaluation entry point is:
#   active-swe-eval --config config/evaluation.json
#
# The direct targets below are useful for debugging individual Recorded,
# Potential, and Judge steps. They use explicit model environment variables and
# do not replace the task-JSON controller workflow.
#
# Defaults are conservative:
# - DATA must be supplied from the separately distributed Hugging Face dataset.
# - Recorded/Potential generation and Judge use the configured model API; oracle
#   evaluations remain offline. Claude Code Git restrictions come from
#   active_swe/claude_disallowed_tools.txt.
# - Original git history is sanitized unless KEEP_ORIGINAL_GIT=1 is passed.
#
# Examples:
#   export API_KEY='<your-key>'
#   make full-flow LIMIT=5 BASE_URL=URL TOOLS_DIR=./claude-tools MODEL=MODEL
#   make recorded-eval SUBMISSION=predictions.jsonl

PY ?= python3

DATA_PRIMARY ?=
DATA_EXTEND ?=
DATA ?= $(DATA_PRIMARY)
DATA_PATHS := $(if $(strip $(DATA_PRIMARY)),$(DATA_PRIMARY),$(DATA))
ifneq ($(strip $(DATA_EXTEND)),)
DATA_PATHS += $(DATA_EXTEND)
endif

TASK_ID ?= manual
RUN_TIMESTAMP ?= $(shell date -u +%Y%m%dT%H%M%SZ)
RUN_ROOT ?= ./runs/$(TASK_ID)/$(RUN_TIMESTAMP)
OUTDIR ?= $(RUN_ROOT)/results
WORKDIR ?= $(RUN_ROOT)/debug
CONCURRENCY ?= 4
IMAGE_PULL_CONCURRENCY ?= 4
LIMIT ?= 0
MAX_TURNS ?= 300
CLAUDE_TIMEOUT_SECONDS ?= 5400

MODEL ?=
BASE_URL ?=
API_KEY ?=
TOOLS_DIR ?=
SUBMISSION ?=
RECORDED_RESULT ?= $(OUTDIR)/recorded.jsonl
POTENTIAL_RESULT ?= $(OUTDIR)/potential.jsonl
JUDGE_RESULT ?= $(OUTDIR)/judge.jsonl

# Recorded/Potential are offline except for their fixed-destination API tunnel.
ALLOW_NETWORK ?= 0
API_TUNNEL_SOCKET ?= $(ACTIVE_SWE_API_TUNNEL_SOCKET)
API_TUNNEL_BRIDGE ?= $(ACTIVE_SWE_API_TUNNEL_BRIDGE)
# Judge keeps its separate, existing network behavior.
JUDGE_ALLOW_NETWORK ?= 1
KEEP_ORIGINAL_GIT ?= 0
PULL ?= 0
RESUME ?= 0

GEN_NETWORK_FLAG :=
API_TUNNEL_FLAG :=
JUDGE_NETWORK_FLAG :=
GIT_FLAG :=
PULL_FLAG :=
RESUME_FLAG :=
LIMIT_FLAG :=
ifeq ($(ALLOW_NETWORK),1)
GEN_NETWORK_FLAG := --allow-network
endif
ifneq ($(strip $(API_TUNNEL_SOCKET)$(API_TUNNEL_BRIDGE)),)
API_TUNNEL_FLAG := --api-tunnel-socket "$(API_TUNNEL_SOCKET)" --api-tunnel-bridge "$(API_TUNNEL_BRIDGE)"
endif
ifeq ($(JUDGE_ALLOW_NETWORK),1)
JUDGE_NETWORK_FLAG := --allow-network
endif
ifeq ($(KEEP_ORIGINAL_GIT),1)
GIT_FLAG := --keep-original-git
endif
ifeq ($(PULL),1)
PULL_FLAG := --pull
endif
ifeq ($(RESUME),1)
RESUME_FLAG := --resume
endif
ifneq ($(LIMIT),0)
LIMIT_FLAG := --limit $(LIMIT)
endif

.PHONY: help install validate validate-data pull-images pull-first build-api-tunnel full-flow recorded-gen recorded-eval potential-gen potential-eval judge metrics compile clean require-data require-api require-recorded-potential-network require-submission require-recorded-result require-potential-result require-potential-evaluated

help:
	@echo "Active-SWE developer utilities"
	@echo "  Canonical evaluation: active-swe-eval --config config/evaluation.json"
	@echo ""
	@echo "Data variables:"
	@echo "  DATA=<path to a downloaded Hugging Face JSONL>"
	@echo "  DATA_PRIMARY=<path to the downloaded Active-SWE JSONL>"
	@echo "  DATA_EXTEND=<path to the downloaded extended JSONL>"
	@echo ""
	@echo "Common variables for direct targets:"
	@echo "  LIMIT=0                  0 means full dataset; e.g. LIMIT=5 for smoke"
	@echo "  CONCURRENCY=4"
	@echo "  MAX_TURNS=300            per-task Claude Code turn limit"
	@echo "  CLAUDE_TIMEOUT_SECONDS=5400  per-task Claude Code limit (90 min)"
	@echo "  TASK_ID=manual           direct-run task ID"
	@echo "  RUN_ROOT=<run-root>      default: ./runs/<task-id>/<timestamp>"
	@echo "  OUTDIR=<run-root>/results"
	@echo "  WORKDIR=<run-root>/debug"
	@echo "  MODEL=<model>            required for generation/Judge targets"
	@echo "  BASE_URL=<url>           required for generation/Judge targets"
	@echo "  API_TUNNEL_SOCKET=<path> Recorded/Potential fixed-destination tunnel socket"
	@echo "  API_TUNNEL_BRIDGE=<path> Recorded/Potential bridge file or bundle directory"
	@echo "  ALLOW_NETWORK=0          set 1 only for unrestricted local debugging"
	@echo "  JUDGE_ALLOW_NETWORK=1    Judge network behavior, separate from Recorded/Potential"
	@echo "  KEEP_ORIGINAL_GIT=0      official runs should keep this at 0"
	@echo "  PULL=0                   set to 1 to docker pull missing images in runners"
	@echo "  RESUME=0                set to 1 to skip completed (set, instance_id) rows"
	@echo ""
	@echo "Targets:"
	@echo "  make install             pip install -e ."
	@echo "  make validate            schema/data checks"
	@echo "  make pull-images DATA=<JSONL>  pull unique images from JSONL"
	@echo "  make pull-first DATA=<JSONL>   pull the first image from JSONL"
	@echo "  make build-api-tunnel    rebuild the Recorded/Potential socket bridge with Go"
	@echo "  make full-flow LIMIT=5   run Recorded -> Potential -> Judge -> metrics"
	@echo "  make recorded-gen LIMIT=5      generate and evaluate code patches"
	@echo "  make recorded-eval SUBMISSION=predictions.jsonl"
	@echo "  make potential-gen RECORDED_RESULT=<run-root>/results/recorded.jsonl"
	@echo "  make potential-eval RECORDED_RESULT=... SUBMISSION=potential_predictions.jsonl"
	@echo "  make judge POTENTIAL_RESULT=<run-root>/results/potential.jsonl"
	@echo "  make metrics             compute LR/LP/Resolved/Count/TV/Revealed"
	@echo "  make compile             Python compile check"
	@echo "  make clean               remove local run outputs and pycache"

install:
	$(PY) -m pip install -e .

require-api:
	@test -n "$(API_KEY)" || (echo "ERROR: API_KEY is required for generation/Judge targets" >&2; exit 2)
	@test -n "$(BASE_URL)" || (echo "ERROR: BASE_URL is required for generation/Judge targets" >&2; exit 2)
	@test -n "$(MODEL)" || (echo "ERROR: MODEL is required for generation/Judge targets" >&2; exit 2)
	@test -n "$(TOOLS_DIR)" || (echo "ERROR: TOOLS_DIR is required for generation/Judge targets" >&2; exit 2)

require-recorded-potential-network:
	@if [ "$(ALLOW_NETWORK)" = "1" ]; then \
	  :; \
	else \
	  test -S "$(API_TUNNEL_SOCKET)" || (echo "ERROR: API_TUNNEL_SOCKET must name a live Unix socket" >&2; exit 2); \
	  test -e "$(API_TUNNEL_BRIDGE)" || (echo "ERROR: API_TUNNEL_BRIDGE must name a bridge file or bundle directory" >&2; exit 2); \
	  test -d "$(API_TUNNEL_BRIDGE)" || test -x "$(API_TUNNEL_BRIDGE)" || (echo "ERROR: API_TUNNEL_BRIDGE file must be executable" >&2; exit 2); \
	fi

require-data:
	@test -n "$(DATA)" || (echo "ERROR: DATA=<path to a Hugging Face JSONL> is required" >&2; exit 2)
	@test -f "$(DATA)" || (echo "ERROR: DATA was not found" >&2; exit 2)

require-submission:
	@test -n "$(SUBMISSION)" || (echo "ERROR: SUBMISSION=<jsonl> is required" >&2; exit 2)
	@test -f "$(SUBMISSION)" || (echo "ERROR: SUBMISSION was not found" >&2; exit 2)

require-recorded-result:
	@test -f "$(RECORDED_RESULT)" || (echo "ERROR: RECORDED_RESULT was not found" >&2; exit 2)

require-potential-result:
	@test -f "$(POTENTIAL_RESULT)" || (echo "ERROR: POTENTIAL_RESULT was not found" >&2; exit 2)

require-potential-evaluated: require-potential-result
	$(PY) scripts/validate_potential_for_judge.py "$(POTENTIAL_RESULT)" \
		--output $(OUTDIR)/potential_for_judge_validation.json

validate: require-data validate-data compile

validate-data:
	$(PY) scripts/validate_data.py $(DATA_PATHS) \
		--output $(OUTDIR)/data_validation.json

pull-images: require-data
	bash scripts/download_images.sh $(DATA) $(IMAGE_PULL_CONCURRENCY)

pull-first: require-data
	bash scripts/download_images.sh $(DATA) 1 1

build-api-tunnel:
	bash scripts/build_api_socket_bridge.sh

full-flow: require-api require-data
	mkdir -p $(OUTDIR) $(WORKDIR)
	$(MAKE) recorded-gen \
		DATA="$(DATA)" OUTDIR="$(OUTDIR)" WORKDIR="$(WORKDIR)" \
		MODEL="$(MODEL)" BASE_URL="$(BASE_URL)" TOOLS_DIR="$(TOOLS_DIR)" \
		CONCURRENCY="$(CONCURRENCY)" LIMIT="$(LIMIT)" ALLOW_NETWORK="$(ALLOW_NETWORK)" \
		API_TUNNEL_SOCKET="$(API_TUNNEL_SOCKET)" API_TUNNEL_BRIDGE="$(API_TUNNEL_BRIDGE)" \
		MAX_TURNS="$(MAX_TURNS)" CLAUDE_TIMEOUT_SECONDS="$(CLAUDE_TIMEOUT_SECONDS)" \
		KEEP_ORIGINAL_GIT="$(KEEP_ORIGINAL_GIT)" PULL="$(PULL)" RESUME="$(RESUME)"
	$(MAKE) potential-gen \
		DATA="$(DATA)" OUTDIR="$(OUTDIR)" WORKDIR="$(WORKDIR)" RECORDED_RESULT="$(OUTDIR)/recorded.jsonl" \
		MODEL="$(MODEL)" BASE_URL="$(BASE_URL)" TOOLS_DIR="$(TOOLS_DIR)" \
		CONCURRENCY="$(CONCURRENCY)" LIMIT="$(LIMIT)" ALLOW_NETWORK="$(ALLOW_NETWORK)" \
		API_TUNNEL_SOCKET="$(API_TUNNEL_SOCKET)" API_TUNNEL_BRIDGE="$(API_TUNNEL_BRIDGE)" \
		MAX_TURNS="$(MAX_TURNS)" CLAUDE_TIMEOUT_SECONDS="$(CLAUDE_TIMEOUT_SECONDS)" \
		KEEP_ORIGINAL_GIT="$(KEEP_ORIGINAL_GIT)" PULL="$(PULL)" RESUME="$(RESUME)"
	$(MAKE) judge \
		DATA="$(DATA)" OUTDIR="$(OUTDIR)" WORKDIR="$(WORKDIR)" POTENTIAL_RESULT="$(OUTDIR)/potential.jsonl" \
		MODEL="$(MODEL)" BASE_URL="$(BASE_URL)" TOOLS_DIR="$(TOOLS_DIR)" \
		CONCURRENCY="$(CONCURRENCY)" LIMIT="$(LIMIT)" JUDGE_ALLOW_NETWORK="$(JUDGE_ALLOW_NETWORK)" \
		MAX_TURNS="$(MAX_TURNS)" CLAUDE_TIMEOUT_SECONDS="$(CLAUDE_TIMEOUT_SECONDS)" \
		KEEP_ORIGINAL_GIT="$(KEEP_ORIGINAL_GIT)" PULL="$(PULL)" RESUME="$(RESUME)"
	$(MAKE) metrics \
		DATA="$(DATA)" OUTDIR="$(OUTDIR)" \
		RECORDED_RESULT="$(OUTDIR)/recorded.jsonl" POTENTIAL_RESULT="$(OUTDIR)/potential.jsonl" JUDGE_RESULT="$(OUTDIR)/judge.jsonl"

recorded-gen: require-api require-data require-recorded-potential-network
	mkdir -p $(OUTDIR) $(WORKDIR)
	$(PY) -m active_swe.run_recorded --input $(DATA) \
		--output $(RECORDED_RESULT) \
		--model $(MODEL) --base-url "$(BASE_URL)" \
		--tools-dir "$(TOOLS_DIR)" \
		--workdir $(WORKDIR)/recorded \
		--concurrency $(CONCURRENCY) --max-turns $(MAX_TURNS) --claude-timeout-seconds $(CLAUDE_TIMEOUT_SECONDS) $(LIMIT_FLAG) $(RESUME_FLAG) $(GEN_NETWORK_FLAG) $(API_TUNNEL_FLAG) $(GIT_FLAG) $(PULL_FLAG)

recorded-eval: require-data require-submission
	mkdir -p $(OUTDIR) $(WORKDIR)
	$(PY) -m active_swe.run_recorded --eval --input $(DATA) \
		--eval-input $(SUBMISSION) \
		--output $(RECORDED_RESULT) \
		--workdir $(WORKDIR)/recorded_eval \
		--concurrency $(CONCURRENCY) $(LIMIT_FLAG) $(RESUME_FLAG) $(GIT_FLAG) $(PULL_FLAG)

potential-gen: require-api require-data require-recorded-result require-recorded-potential-network
	mkdir -p $(OUTDIR) $(WORKDIR)
	$(PY) -m active_swe.run_potential --input $(DATA) \
		--result $(RECORDED_RESULT) \
		--output $(POTENTIAL_RESULT) \
		--model $(MODEL) --base-url "$(BASE_URL)" \
		--tools-dir "$(TOOLS_DIR)" \
		--workdir $(WORKDIR)/potential \
		--concurrency $(CONCURRENCY) --max-turns $(MAX_TURNS) --claude-timeout-seconds $(CLAUDE_TIMEOUT_SECONDS) $(LIMIT_FLAG) $(RESUME_FLAG) $(GEN_NETWORK_FLAG) $(API_TUNNEL_FLAG) $(GIT_FLAG) $(PULL_FLAG)

potential-eval: require-data require-recorded-result require-submission
	mkdir -p $(OUTDIR) $(WORKDIR)
	$(PY) -m active_swe.run_potential --eval --input $(DATA) \
		--result $(RECORDED_RESULT) \
		--eval-input $(SUBMISSION) \
		--output $(POTENTIAL_RESULT) \
		--workdir $(WORKDIR)/potential_eval \
		--concurrency $(CONCURRENCY) $(LIMIT_FLAG) $(RESUME_FLAG) $(GIT_FLAG) $(PULL_FLAG)

judge: require-api require-data require-potential-evaluated
	mkdir -p $(OUTDIR) $(WORKDIR)
	$(PY) -m active_swe.run_judge \
		--input $(POTENTIAL_RESULT) --input-data $(DATA) \
		--output $(JUDGE_RESULT) \
		--model $(MODEL) --base-url "$(BASE_URL)" \
		--tools-dir "$(TOOLS_DIR)" \
		--workdir $(WORKDIR)/judge \
		--concurrency $(CONCURRENCY) --max-turns $(MAX_TURNS) --claude-timeout-seconds $(CLAUDE_TIMEOUT_SECONDS) $(LIMIT_FLAG) $(RESUME_FLAG) $(JUDGE_NETWORK_FLAG) $(PULL_FLAG)

metrics: require-data
	mkdir -p $(OUTDIR)
	@RECORDED_ARG=""; POTENTIAL_ARG=""; JUDGE_ARG=""; \
	if [ -f "$(RECORDED_RESULT)" ]; then RECORDED_ARG="--recorded $(RECORDED_RESULT)"; else echo "WARN: recorded result was not found; LR, LP, and Resolved become 0" >&2; fi; \
	if [ -f "$(POTENTIAL_RESULT)" ]; then POTENTIAL_ARG="--potential $(POTENTIAL_RESULT)"; else echo "WARN: potential result was not found; Count and TV become 0" >&2; fi; \
	if [ -f "$(JUDGE_RESULT)" ]; then JUDGE_ARG="--judge $(JUDGE_RESULT)"; else echo "WARN: Judge result was not found; Revealed becomes 0" >&2; fi; \
	$(PY) scripts/compute_metrics.py --input $(DATA) $$RECORDED_ARG $$POTENTIAL_ARG $$JUDGE_ARG \
		--output $(OUTDIR)/metrics.json --table

compile:
	$(PY) -m py_compile active_swe/api_tunnel.py active_swe/container_paths.py active_swe/run_recorded.py active_swe/run_potential.py active_swe/run_judge.py scripts/api_egress_tunnel.py scripts/compute_metrics.py scripts/validate_potential_for_judge.py
	$(PY) -m compileall -q active_swe

clean:
	rm -rf $(OUTDIR) $(WORKDIR)
	find . -name '__pycache__' -type d -prune -exec rm -rf {} +
	find . -name '*.pyc' -delete

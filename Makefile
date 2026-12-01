.PHONY: setup skillsbench-prepare test lint check smoke clean

PYTHON ?= python3
UV ?= uv
VENV ?= .venv
EXPERIMENT := experiments/tau-knowledge/skill-evolution
QWEN_EXPERIMENT := experiments/skillsbench-qwen38
PYTHON_PATHS := src baselines $(EXPERIMENT)/tests $(EXPERIMENT)/scripts $(QWEN_EXPERIMENT)/run.py $(QWEN_EXPERIMENT)/gpu_queue.py $(QWEN_EXPERIMENT)/smoke_evidence.py $(QWEN_EXPERIMENT)/tests $(QWEN_EXPERIMENT)/runtime/serve.py $(QWEN_EXPERIMENT)/runtime/qwen_plain_responses_parser.py

setup:
	UV_PROJECT_ENVIRONMENT=$(VENV) $(UV) sync --frozen --all-extras --python $(PYTHON)

skillsbench-prepare:
	PINNED_CODEX_DIR="$${PINNED_CODEX_DIR:-$${XDG_CACHE_HOME:-$$HOME/.cache}/skill-creation/tools/codex-0.160.1}" \
	HF_HOME="$${HF_HOME:-$$HOME/.cache/huggingface}" \
	GPU="$(or $(GPU),0)" PREP_JOBS="$(or $(PREP_JOBS),8)" bash $(EXPERIMENT)/runs/skillsbench/full-85-v8-handoff/operator.sh bootstrap

test:
	$(VENV)/bin/python -m pytest -q

lint:
	$(VENV)/bin/ruff check $(PYTHON_PATHS)
	$(VENV)/bin/ruff format --check $(PYTHON_PATHS)

check: test lint
	$(VENV)/bin/python -m compileall -q $(PYTHON_PATHS)
	$(VENV)/bin/python -c 'from tau_skill_evolution.spec import SKILLSBENCH_CONFIG, load_spec; load_spec(); load_spec(SKILLSBENCH_CONFIG)'

smoke:
	VENV="$(VENV)" bash baselines/skillsbench/no-skill/smoke.sh

clean:
	find $(PYTHON_PATHS) -type d -name __pycache__ -prune -exec rm -r {} +
	find $(QWEN_EXPERIMENT)/runtime -maxdepth 1 -type d -name __pycache__ -prune -exec rm -r {} +
	rm -rf .pytest_cache .ruff_cache build dist src/*.egg-info $(EXPERIMENT)/src/*.egg-info

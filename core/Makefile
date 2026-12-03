# Core dev tasks. Bakes in two env settings so every command is robust:
#   UV_PROJECT_ENVIRONMENT -> keep the venv OUTSIDE iCloud-synced Documents
#                             (iCloud creates "name 2.ext" copies that corrupt .venv)
#   PYTHONPATH=src         -> import the package regardless of editable-install state
#
# For ad-hoc `uv` commands outside make, export the same:
#   export UV_PROJECT_ENVIRONMENT="$HOME/.venvs/arango-memory"
export UV_PROJECT_ENVIRONMENT := $(HOME)/.venvs/arango-memory
export PYTHONPATH := src

UVRUN := uv run --no-sync

.PHONY: sync dev check test lint type ci clean-venv benchmark longmemeval handoff-eval recall-curve spacy-model test-crewai mcp-floor

# LoCoMo benchmark (§23). Override DATASET/MODE/K; needs a running ArangoDB and, for a
# real run, real providers (EMBEDDING_PROVIDER=openai GENERATION_PROVIDER=anthropic + keys).
DATASET ?= tests/data/locomo_smoke.json
MODE    ?= lite
K       ?= 10
RERANK  ?=          # set RERANK=--rerank to cross-encoder rerank the fused pool (RQ-2b)
EXTRACT ?=          # set EXTRACT=--extract to build the entity graph while ingesting (LME-1b)

sync:            ## Install/update deps into the relocated venv
	uv sync --extra dev

dev:             ## Run the core API with autoreload
	$(UVRUN) uvicorn arango_memory.api.app:app --reload --port 8080

check:           ## Connection/round-trip probe (set ARANGO_TARGET for cloud)
	$(UVRUN) python -m arango_memory.check

test:            ## Run the test suite
	$(UVRUN) pytest

# The CrewAI adapter against a REAL crewai (CW-1). Own venv: syncing the `crewai` extra into
# the shared one would prune its other extras (rerank, spaCy).
test-crewai: export UV_PROJECT_ENVIRONMENT := $(HOME)/.venvs/arango-memory-crewai
test-crewai:     ## CrewAI adapter tests + types against a real crewai install
	uv sync --extra dev --extra crewai
	$(UVRUN) pytest tests/test_crewai.py tests/test_crewai_unified.py
	$(UVRUN) mypy src/arango_memory/crewai

# Keep in step with the `mcp>=…,<2` range in pyproject.toml. Each run is a real install of the
# package (`.[mcp]`, which the OAuth smoke needs) with mcp pinned to one end of the range; the
# rest resolves fresh (no lockfile), like a user's `pip install arango-memory[mcp]` — which is
# what catches upstream breaks such as pydantic 2.14 (old mcp) or mcp 2.0 (FastMCP renamed).
# --isolated so no local environment can mask a missing dependency.
MCP_FLOOR ?= 1.21.1
MCP_RANGE ?= mcp>=$(MCP_FLOOR),<2
mcp-floor:       ## MCP Streamable HTTP smoke (bearer + OAuth) against the lowest AND newest allowed mcp release
	uv run --isolated --no-project --with "mcp==$(MCP_FLOOR)" --with ".[mcp]" \
	  python scripts/mcp_floor_smoke.py src
	uv run --isolated --no-project --with "$(MCP_RANGE)" --with ".[mcp]" \
	  python scripts/mcp_floor_smoke.py src

lint:            ## Ruff lint
	$(UVRUN) ruff check .

type:            ## Mypy type-check
	$(UVRUN) mypy src

ci: lint type test  ## Everything CI runs

benchmark:       ## LoCoMo benchmark vs §23 (DATASET=… MODE=lite|full|multihop K=…)
	$(UVRUN) python -m arango_memory.eval.benchmark $(DATASET) --mode $(MODE) --k $(K) $(RERANK)

HANDOFF_DATASET ?= tests/data/handoff_smoke.json
handoff-eval:    ## Multi-agent handoff eval vs §23 (MA-5; HANDOFF_DATASET=…)
	$(UVRUN) python -m arango_memory.eval.handoff $(HANDOFF_DATASET)

# LongMemEval end-to-end answer-accuracy benchmark (LME-1, §23). BYO dataset: convert the
# official longmemeval_s.json first, then run. Reuses MODE/RERANK/EXTRACT (its own LME_K: 20); a real run needs
# EMBEDDING_PROVIDER=openai + GENERATION_PROVIDER=anthropic (+ keys) for answers + judge.
# Graph-on (LME-1b): EXTRACT=--extract with a REAL EXTRACTION_PROVIDER (spacy|haiku) — never the
# default `fake` (every capitalized span → a junk Concept node, which lowers accuracy).
LME_DATASET ?= tests/data/longmemeval_smoke.json
LME_K   ?= 20
longmemeval:     ## LongMemEval QA-accuracy benchmark (LME-1; LME_DATASET=… MODE=… LME_K=… RERANK=… EXTRACT=…)
	$(UVRUN) python -m arango_memory.eval.longmemeval $(LME_DATASET) --mode $(MODE) --k $(LME_K) $(RERANK) $(EXTRACT)

# Fetch spaCy's small English NER model for EXTRACTION_PROVIDER=spacy (LME-1b graph-on run).
# Needs the `extraction-spacy` (or `extraction`) extra installed first.
spacy-model:     ## Download spaCy en_core_web_sm for EXTRACTION_PROVIDER=spacy (LME-1b)
	$(UVRUN) python -m spacy download en_core_web_sm

# Recall-vs-corpus-size curve (RCV-1). Input is a POOLED MuSiQue file
# (musique_convert --pooled). Real curve needs EMBEDDING_PROVIDER=openai + a key.
CURVE_DATASET ?= tests/data/recall_curve_smoke.json
CURVE_CSV     ?= recall_curve.csv
recall-curve:    ## Recall vs corpus size — fused vs vector-only vs BM25 (RCV-1; CURVE_DATASET=…)
	$(UVRUN) python -m arango_memory.eval.recall_curve $(CURVE_DATASET) --csv $(CURVE_CSV)

clean-venv:      ## Rebuild the relocated venv from scratch
	rm -rf "$(UV_PROJECT_ENVIRONMENT)" && uv sync --extra dev

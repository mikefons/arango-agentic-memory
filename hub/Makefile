# Hub dev tasks. Like core/Makefile, the venv lives outside synced folders. It is the hub's own,
# so installing the hub never changes the environment the core is tested in.
export UV_PROJECT_ENVIRONMENT := $(HOME)/.venvs/arango-memory-hub
export PYTHONPATH := src

UVRUN := uv run --no-sync

.PHONY: sync dev test lint type ci core-tests image

sync:            ## Install/update deps into the hub's venv
	uv sync --locked --extra dev

dev:             ## Run the hub with autoreload on :8090
	$(UVRUN) uvicorn --factory arango_memory_hub.api.app:create_app --reload --port 8090

test:            ## Run the hub's tests
	$(UVRUN) pytest

lint:            ## Ruff lint
	$(UVRUN) ruff check .

type:            ## Mypy type-check
	$(UVRUN) mypy src

ci: lint type test  ## Everything CI runs

core-tests:      ## The core's own test suite, with the hub installed beside it (rule A6)
	uv sync --locked --extra dev --extra core-tests
	cd ../core && PYTHONPATH=src $(UVRUN) --project ../hub pytest

image:           ## Build the hub's container image (the context is the repository root)
	docker build -t arango-memory-hub:dev -f Dockerfile ..

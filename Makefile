# Developer task runner for primer.
#
# These targets use the same selection as CI (.github/workflows/ci.yml),
# which distributes unit modules and combines raw coverage. The repo
# standardizes on uv (see README / CONTRIBUTING.md).

# The narrowed unit sweep shared by `test` and `cov`, kept in one place so
# the two stay identical to each other and to CI.
PYTEST_IGNORES := \
	--ignore=tests/distributed \
	--ignore=tests/ui_e2e \
	--ignore=tests/e2e \
	--ignore=tests/integration \
	--ignore=tests/docs

.PHONY: help setup test lint fmt cov docs-hygiene serve docker-build docker-build-slim docker-build-all

# Optional-backend extras baked into the slim image: the light operational
# set (k8s/docker/channels/lance/s3), dropping the multi-GB huggingface + docling
# torch stack. Override on the CLI to curate a different slim set.
SLIM_EXTRAS ?= --extra kubernetes --extra docker --extra channels --extra lance --extra s3

help: ## Show this help
	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

setup: ## Install dependencies (uv sync --all-extras)
	uv sync --all-extras

test: ## Run the narrowed unit sweep (docs/e2e/distributed/ui_e2e/integration excluded)
	uv run pytest tests/ -q $(PYTEST_IGNORES) --tb=short

lint: ## Lint with ruff (matches the CI lint job)
	uv run ruff check .
	uv run python scripts/check_growth.py

fmt: ## Auto-fix lint findings and sort/format what ruff can fix safely
	uv run ruff check --fix .

cov: ## Run the unit sweep with coverage and enforce the 80% threshold (the CI gate)
	uv run pytest tests/docs/ -q --tb=short \
		--cov=primer \
		--cov-report= \
		--cov-fail-under=0
	uv run pytest tests/ -q $(PYTEST_IGNORES) \
		--cov-append \
		--cov=primer \
		--cov-report=term-missing:skip-covered \
		--cov-report=xml:coverage.xml \
		--cov-fail-under=80 \
		--tb=short

docs-hygiene: ## Run the docs hygiene suite (em-dash ban, links, frontmatter)
	uv run pytest tests/docs/ -q --tb=short

serve: ## Start the API server (with embedded worker)
	uv run primer api

docker-build: ## Build the primer container image (fat — all extras)
	docker compose build primer

docker-build-slim: ## Build the slim primer image (core + light extras, no huggingface/docling)
	docker build --build-arg UV_SYNC_EXTRAS="$(SLIM_EXTRAS)" -t primer-primer:slim .

docker-build-all: docker-build docker-build-slim ## Build both the fat and slim images

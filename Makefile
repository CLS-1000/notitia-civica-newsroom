# [Notitia Civica Newsroom] everyday commands. `make help` lists them.
# Settings come from .env (copied from .env.example on first `make setup`).

SHELL := /bin/bash
.DEFAULT_GOAL := help
# Load .env into every recipe without executing it as a script.
LOAD_ENV := set -a; [ -f .env ] && source .env; set +a;

.PHONY: help setup env db run api test lint typecheck check site secrets

help: ## List the commands
	@grep -hE '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-10s %s\n", $$1, $$2}'

setup: env ## Install Python (uv, locked) and website (npm ci) dependencies
	uv sync --locked
	cd web_public && npm ci

env: ## Create .env from .env.example if it is missing
	@[ -f .env ] || { cp .env.example .env; echo "created .env from .env.example"; }

db: env ## Create the ledger database from DATABASE_URL and apply migrations/
	@$(LOAD_ENV) uv run python scripts/setup_db.py

run: env ## Start the Penfield Desk (http://127.0.0.1:8000 unless PENFIELD_PORT is set)
	@$(LOAD_ENV) uv run python -m newsroom.penfield_desk.app

api: env ## Start the platform_api gateway at http://127.0.0.1:8001
	@$(LOAD_ENV) uv run python -m platform_api

test: ## Run the Python test suite (needs PostgreSQL 18 + pgvector, see docs)
	uv run pytest -q

lint: ## Ruff lint
	uv run ruff check .

typecheck: ## mypy strict
	uv run mypy

check: lint typecheck test ## Everything CI runs for Python

site: ## Build the public site with sample data
	cd web_public && npm run build:sample

secrets: ## Scan tracked files for secrets not in .secrets.baseline
	uvx detect-secrets==1.5.0 scan --exclude-files '(^|/)(\.venv|node_modules|\.pgdev)/|package-lock\.json$$|uv\.lock$$|^\.secrets\.baseline$$' > .secrets.scan.json
	python3 scripts/check_secrets.py .secrets.scan.json; status=$$?; rm -f .secrets.scan.json; exit $$status

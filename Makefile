# ============================================================
# Industrial RAG Platform — Makefile
# ============================================================
# Usage: make <target>
# Run `make help` to list all available targets.
#
# Prerequisites:
#   - Docker Desktop (or Docker Engine + Docker Compose)
#   - uv (for tests and lint, which run without Docker)
#     Install uv: curl -LsSf https://astral.sh/uv/install.sh | sh
# ============================================================

.PHONY: help dev prod build stop logs logs-ollama status test test-live test-cov \
        lint format install-dev eval eval-retrieval demo pull-models list-models \
        init-collection clean clean-soft

# Default target
.DEFAULT_GOAL := help

# ── Help ─────────────────────────────────────────────────────────────────────
help: ## Show this help message
	@echo ""
	@echo "Industrial RAG Platform"
	@echo "========================"
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-22s\033[0m %s\n", $$1, $$2}'
	@echo ""

# ── Development ───────────────────────────────────────────────────────────────
dev: ## Build images and start all services with hot reload
	@test -f .env || cp .env.example .env
	docker compose up -d --build
	@echo ""
	@echo "\033[32mServices starting...\033[0m"
	@echo "  Web interface:    http://localhost:3000"
	@echo "  API (with docs):  http://localhost:8000/docs"
	@echo "  Qdrant Web UI:    http://localhost:6333/dashboard"
	@echo "  Ollama API:       http://localhost:11434"
	@echo ""
	@echo "NOTE: Ollama downloads models on first run (~2.3 GB total)."
	@echo "      This can take several minutes on a slow connection."
	@echo "      Monitor progress with: make logs-ollama"
	@echo ""
	@echo "Run \033[36mmake logs\033[0m to tail application logs."

prod: ## Start the deployment stack (needs API_KEY in .env)
	docker compose -f docker-compose.prod.yml up -d --build

build: ## Build Docker images without starting services
	docker compose build

stop: ## Stop all running services (preserves volumes)
	docker compose stop

logs: ## Tail application logs
	docker compose logs -f app

logs-ollama: ## Tail Ollama logs (useful to monitor model downloads)
	docker compose logs -f ollama

status: ## Show service health status
	docker compose ps

# ── Tests and code quality (no Docker needed) ────────────────────────────────
install-dev: ## Install the project with all extras into .venv
	uv sync --all-extras

test: ## Run unit and component tests
	uv run pytest

test-cov: ## Run tests with a coverage report
	uv run pytest --cov=app --cov-report=term-missing

test-live: ## Test the running stack with real models (after make dev)
	RAG_BASE_URL=http://localhost:8000 uv run pytest tests/live

lint: ## Check code style
	uv run ruff check .
	uv run black --check .

format: ## Fix code style
	uv run ruff check --fix .
	uv run black .

# ── Ollama Model Management ───────────────────────────────────────────────────
pull-models: ## Manually pull Ollama models (normally handled automatically on first start)
	docker compose exec ollama ollama pull llama3.2:3b
	docker compose exec ollama ollama pull nomic-embed-text

list-models: ## List models available in the running Ollama instance
	docker compose exec ollama ollama list

# ── Database ──────────────────────────────────────────────────────────────────
init-collection: ## Create the Qdrant vector collection (idempotent — safe to run multiple times)
	docker compose exec app python scripts/init_collection.py

# ── Demo and evaluation (after make dev) ─────────────────────────────────────
demo: ## Load the demo manual
	docker compose exec app python scripts/seed_demo_data.py

eval-retrieval: ## Measure search quality
	docker compose exec app python -m evaluation.retrieval_eval

eval: demo ## Measure answer quality on the demo manual
	docker compose exec app python -m evaluation.run_ragas

# ── Cleanup ───────────────────────────────────────────────────────────────────
clean: ## Stop services and remove containers, networks, and volumes (DESTRUCTIVE)
	@echo "\033[33mThis will delete all Docker volumes including Qdrant data and downloaded models.\033[0m"
	@read -p "Are you sure? [y/N] " confirm && [ "$$confirm" = "y" ] || exit 1
	docker compose down -v --remove-orphans
	find . -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
	find . -type f -name "*.pyc" -delete 2>/dev/null || true
	find . -type d -name ".pytest_cache" -exec rm -rf {} + 2>/dev/null || true
	find . -type d -name "htmlcov" -exec rm -rf {} + 2>/dev/null || true
	@echo "\033[32mClean complete.\033[0m"

clean-soft: ## Stop services and remove containers but KEEP volumes (data preserved)
	docker compose down --remove-orphans

# syntax=docker/dockerfile:1
# Targets:
#   dev      evaluation tools included; docker-compose.yml mounts the source
#   runtime  small, non-root image for deployment (the default)

FROM ghcr.io/astral-sh/uv:0.13-python3.12-trixie-slim AS builder
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    FASTEMBED_CACHE_PATH=/opt/fastembed
# Exact versions from uv.lock, so every build installs the same packages.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project
# Bundle the keyword-search model so the container needs no download at runtime.
RUN .venv/bin/python -c "from fastembed import SparseTextEmbedding; SparseTextEmbedding('Qdrant/bm25')"

FROM builder AS builder-dev
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-install-project --extra eval

FROM python:3.12-slim-trixie AS base
WORKDIR /app
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    FASTEMBED_CACHE_PATH=/opt/fastembed
RUN useradd --create-home --uid 1000 app \
    && install -d -o app -g app /app/uploads
COPY --from=builder /opt/fastembed /opt/fastembed
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=5 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:8000/v1/health/live', timeout=4)"]
# One worker on purpose: ingestion jobs and metrics live in this process.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--log-level", "warning"]

FROM base AS dev
COPY --from=builder-dev /app/.venv ./.venv
COPY app/ ./app/
COPY scripts/ ./scripts/
COPY evaluation/ ./evaluation/
USER app

FROM base AS runtime
COPY --from=builder /app/.venv ./.venv
COPY app/ ./app/
USER app

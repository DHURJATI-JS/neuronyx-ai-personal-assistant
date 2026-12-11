# NEURONYX web app image. Build-time: compiles Tailwind CSS + minifies JS. Runtime: non-root uvicorn.
FROM python:3.13-slim-trixie AS base

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app

COPY pyproject.toml uv.lock* README.md ./
RUN uv sync --no-dev --no-install-project --frozen 2>/dev/null || uv sync --no-dev --no-install-project

COPY neuronyx ./neuronyx
COPY scripts ./scripts
RUN uv sync --no-dev --frozen 2>/dev/null || uv sync --no-dev \
 && uv pip install pytailwindcss \
 && python scripts/build_assets.py \
 && useradd --system --uid 10001 --home /app nyx \
 && mkdir -p /app/data && chown -R nyx:nyx /app/data

USER nyx
EXPOSE 8770
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8770/healthz', timeout=4).status == 200 else 1)"
CMD ["python", "-m", "neuronyx"]

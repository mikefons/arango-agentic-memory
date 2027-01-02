# Build from the repository root, because the hub installs the core beside it:
#   docker build -f hub/Dockerfile .
# hub/Dockerfile.dockerignore limits what is sent from the root.
# The same pinned base as core/Dockerfile.
FROM python:3.14.11-slim@sha256:03d49e06b761277805c529646a538515c22d7b1e2240fc62b704b0e027a2ae2e

RUN apt-get update && apt-get -y upgrade && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall -y pip

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app/hub
COPY core/pyproject.toml core/README.md core/LICENSE core/NOTICE /app/core/
COPY core/src /app/core/src
COPY hub/pyproject.toml hub/uv.lock hub/README.md hub/LICENSE hub/NOTICE ./
COPY hub/src ./src
RUN uv sync --locked --no-dev --no-editable

ENV PATH=/app/hub/.venv/bin:$PATH HUB_HOST=0.0.0.0

RUN useradd --create-home --uid 10001 app
USER app

EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8090/health', timeout=2).status==200 else 1)"

CMD ["arango-memory-hub", "serve"]

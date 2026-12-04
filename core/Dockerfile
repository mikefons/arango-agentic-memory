# Digest-pinned for reproducible, supply-chain-safe builds. The tag lets Dependabot propose
# newer patch releases; the digest is what is pulled.
# Pin the multi-arch *index* digest, not a per-arch manifest: a manifest digest locks the
# build to one architecture, so arm64 hosts silently get an emulated amd64 image. The
# index still pins exact content — Docker just resolves the right platform from it.
# 3.14 (not the library's 3.11 floor) because it's the oldest line with no fixable High
# advisories against the CPython interpreter itself (IMG-1); the wheel still supports >=3.11.
FROM python:3.14.10-slim@sha256:f57c4c23b985d95deea5bc5249e2f9c8a512b4cc9d5d3fd31900cbd2f5f0a604

# Debian security updates newer than the pinned base (e.g. OpenSSL), and drop the base
# image's system pip: the app runs from the uv venv and never uses it.
RUN apt-get update && apt-get -y upgrade && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall -y pip

# uv for fast, reproducible installs
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
COPY src ./src

# The `mcp` extra lets this one image also run the MCP server over Streamable HTTP
# (a different command; see docs/adapters/mcp.md). It adds ~9 small packages.
# `extraction-spacy` makes EXTRACTION_PROVIDER=spacy work (the default stays `fake`, which
# never imports it).
# `--locked`: install exactly what uv.lock records (what CI tests), and fail the build if the
# lock is out of date. A new upstream release reaches the image only through a lock update.
RUN uv sync --locked --no-dev --extra mcp --extra extraction-spacy

# spaCy's English model isn't on PyPI, so it is installed from its release, pinned by hash. Its
# minor version must match spaCy's (bounded in pyproject.toml).
RUN echo "en_core_web_sm @ https://github.com/explosion/spacy-models/releases/download/en_core_web_sm-3.8.0/en_core_web_sm-3.8.0-py3-none-any.whl --hash=sha256:1932429db727d4bff3deed6b34cfc05df17794f4a52eeb26cf8928f7c1a0fb85" > /tmp/spacy-model.txt \
    && uv pip install --python .venv/bin/python --require-hashes --no-deps -r /tmp/spacy-model.txt \
    && rm /tmp/spacy-model.txt

# Import from src directly so uvicorn finds the package regardless of the
# editable-install state (uv's src-layout editable .pth can be flaky).
ENV PYTHONPATH=/app/src
# The app venv first on PATH, so `python -m arango_memory.mcp …` (the MCP role) and any
# ad-hoc `python` run inside the container use the synced environment, not the base image's.
ENV PATH=/app/.venv/bin:$PATH

# Run as an unprivileged user (least privilege); own the app dir + venv.
RUN useradd --create-home --uid 10001 app && chown -R app:app /app
USER app

EXPOSE 8080

# Liveness: the process answers /health (always 200 when up; not gated on the DB).
# Orchestrators should additionally wire a readiness probe to /ready (core only).
# HEALTHCHECK_URL points it elsewhere when this image runs the MCP server instead
# (e.g. http://localhost:8000/health).
ENV HEALTHCHECK_URL=http://localhost:8080/health
HEALTHCHECK --interval=30s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request,sys; sys.exit(0 if urllib.request.urlopen(os.environ['HEALTHCHECK_URL'], timeout=2).status==200 else 1)"

CMD ["uv", "run", "--no-sync", "uvicorn", "arango_memory.api.app:app", "--host", "0.0.0.0", "--port", "8080"]

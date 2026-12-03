# syntax=docker/dockerfile:1.7@sha256:a57df69d0ea827fb7266491f2813635de6f17269be881f696fbfdf2d83dda33e
# Generated from Dockerfile by scripts/check_container_contract.py --write.
# Railway uses the same runtime without BuildKit cache mounts.
# Base images are written out in each FROM line (not ARGs) so Dependabot can
# update the tag and digest together.

FROM --platform=$BUILDPLATFORM node:22.23.5-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS frontend
WORKDIR /app/ui
COPY ui/package.json ui/package-lock.json ./
ENV NPM_CONFIG_AUDIT=false NPM_CONFIG_FUND=false
RUN npm ci --prefer-offline
COPY ui/ ./
RUN npm run build

FROM node:22.23.5-bookworm-slim@sha256:be979e5523c76fa4d5ca4ebd3099078f220aa47ec39c48ad5b5df9314debd6eb AS node-runtime
FROM python:3.11.18-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1 AS base
WORKDIR /app
# `apt-get upgrade` pulls Debian security fixes released after the base image was
# built. A cached layer would keep old packages, so release builds pass the UTC
# date as APT_REFRESH; a new value forces this step to run again. For a manual
# rebuild, pass any new value (or use --no-cache). The system setuptools/wheel are
# removed: the app runs from /opt/venv, and their vendored copies of jaraco.context
# and wheel carry known CVEs.
ARG APT_REFRESH=
RUN echo "apt refresh: ${APT_REFRESH:-unset}" \
    && apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends libpq5 curl libatomic1 libstdc++6 ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip uninstall -y setuptools wheel \
    && groupadd --gid 10001 deltallm \
    && useradd --uid 10001 --gid 10001 --create-home deltallm \
    && mkdir -p /app/data \
    && chown 10001:10001 /app/data
# The runtime needs only the node binary (for the bundled Prisma CLI). npm is
# copied into the builder stage alone, so its bundled packages are not shipped.
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
ENV PATH=/opt/venv/bin:$PATH \
    PRISMA_BINARY_CACHE_DIR=/opt/prisma/binaries \
    PRISMA_NODEENV_CACHE_DIR=/opt/prisma/nodeenv \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DELTALLM_CONFIG_PATH=/app/config/config.yaml \
    HOST=0.0.0.0 \
    PORT=4000

FROM base AS builder
ARG INSTALL_PRESIDIO=false
COPY --from=node-runtime /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx \
    && node --version && npm --version
RUN pip install --no-cache-dir --no-deps uv==0.9.28
ENV UV_PROJECT_ENVIRONMENT=/opt/venv UV_LINK_MODE=copy
RUN apt-get update \
    && apt-get install -y --no-install-recommends gcc libpq-dev \
    && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock ./
RUN \
    case "$INSTALL_PRESIDIO" in \
      false) uv sync --frozen --no-dev --no-install-project ;; \
      true) uv sync --frozen --no-dev --no-install-project --extra guardrails-presidio ;; \
      *) exit 2 ;; \
    esac
COPY prisma ./prisma
# Fetch both the Python client engine and the native CLI engine before offline startup.
RUN prisma generate --schema=./prisma/schema.prisma && prisma py fetch \
    && /opt/prisma/binaries/node_modules/.bin/prisma -v
# Compile the generated client at build time, not during bounded startup.
RUN python -m compileall -q /opt/venv/lib/python3.11/site-packages/prisma
COPY src ./src

FROM base
COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/prisma /opt/prisma
COPY --from=builder /app /app
COPY --from=frontend /app/ui/dist ./ui/dist
COPY config.example.yaml ./config.example.yaml
# Use the bundled native CLI so migration Jobs do not import the Python client.
ENV PATH=/opt/prisma/binaries/node_modules/.bin:$PATH
USER 10001:10001
EXPOSE 4000
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
  CMD curl -fsS "http://localhost:${PORT}/health/liveliness" || exit 1
CMD ["python", "-m", "src.server"]

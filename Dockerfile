# Image for the primer API server (+ embedded worker).
#
# Built by `podman compose build primer` (or `--build` on `up`). Used
# by the `primer` service in docker-compose.yml. The companion
# .dockerignore keeps the build context small.
#
# Layer strategy:
#   1. system deps + uv binary           - rarely changes
#   2. pyproject.toml + uv.lock          - changes on dep bumps
#   3. uv sync --no-install-project      - slow; cached on dep bumps only
#   4. project source                    - changes on every code edit
#   5. uv sync (installs project itself) - fast
#   6. baked tokenizer vocabularies      - cheap; last, so it never busts 3
#
# The canvas frame source is resolved by `_resolve_ui_dir()` in
# primer/api/_app_middleware.py: it prefers the packaged copy
# (`primer/_ui/canvas`, force-included into the wheel) and falls back to
# the repo-root `ui/` for an editable/dev checkout.
#
# The console SPA is built by the `web-builder` stage below (Node +
# pnpm) and copied to /app/web/dist, where `_resolve_console_dist_dir()`
# finds it for this editable install. The image serves /console/ from
# the built SPA.

# ----- Tokenizer vocabularies: a tiny stage of its own -----
# Token counting needs the tiktoken vocabularies, and tiktoken's own loader
# fetches them over the network (no timeout) whenever its cache misses. Bake
# them here, verified against the sha256 pins in
# primer/llm/_tokenizer/vocab_pins.py (checked directly, not through tiktoken),
# under a hard wall-clock deadline (a slow DNS lookup or a trickling server cannot
# hold the build). stdlib only, so the stage is cached independently of the
# dependency sync, and `docker build --target tokenizer-vocab .` exercises it alone,
# in seconds.
FROM python:3.12-slim AS tokenizer-vocab
ENV TIKTOKEN_CACHE_DIR=/opt/primer/tiktoken-cache
COPY scripts/bake_tokenizers.py primer/llm/_tokenizer/vocab_pins.py /bake/
RUN python3 /bake/bake_tokenizers.py \
    && python3 /bake/bake_tokenizers.py --check

# ----- console SPA build: a Node stage of its own -----
# The Vite build of web/ lands at /web/dist here; the final stage copies it
# to /app/web/dist, the path `_resolve_console_dist_dir()` resolves for an
# editable install. Built in its own stage so the final image carries no
# Node, pnpm store, or node_modules. The lockfile goes in first so the
# dependency install stays cached until web/pnpm-lock.yaml changes.
FROM node:26-slim AS web-builder
WORKDIR /web
# Node has not shipped corepack since version 25.
RUN npm install --global corepack@latest && corepack enable
COPY web/package.json web/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY web/ ./
RUN pnpm build

FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/app/.venv \
    PATH="/app/.venv/bin:$PATH"

# System deps:
# - curl              was the HEALTHCHECK's own fetch tool; the HEALTHCHECK
#                     now uses python3 instead (see below) so it can assert
#                     on the response body, not just the HTTP status. uv
#                     itself installs via the COPY --from below, not curl,
#                     so nothing in this image still calls curl directly -
#                     kept installed only in case an operator execs in to
#                     debug connectivity; flagging for the Dockerfile owner
#                     to decide whether to drop it.
# - ca-certificates   HTTPS during uv install + runtime fetches
# - git               required by primer/workspace/local/state.py:LocalStateRepo
#                     which uses `git init` / `git commit` for the
#                     workspace's .state/ versioned-state repo. Workspace
#                     creation (POST /v1/workspaces) and all graph-bound
#                     session dispatch fail without it.
# - libatomic1        required by the regopy shared-object (the Rego
#                     evaluator for ToolApprovalPolicy(type="policy")).
#                     Without it, `import regopy` raises OSError from
#                     ctypes.LoadLibrary and every policy-type create
#                     leaks as 500 instead of the intended 422. Surfaced
#                     by U0114 (UI loop) on the primer-app image.
# - tini              the init the ENTRYPOINT runs everything under (see
#                     below): without one, Python is PID 1, which never
#                     wait()s for the processes reparented to it, so every
#                     process a workspace command left behind that later
#                     dies stays a zombie for the life of the container.
# Most python deps (asyncpg, grpcio, pgvector, torch, transformers)
# ship manylinux wheels for cp313, so no build toolchain is needed.
# Add `build-essential` here if a future dep requires compilation.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl ca-certificates git libatomic1 \
       libgl1 libglib2.0-0 libxcb1 tini \
    && rm -rf /var/lib/apt/lists/*

# Install uv (standalone binary, ~25 MB) directly to /usr/local/bin so
# it's on PATH for all subsequent layers.
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /usr/local/bin/

WORKDIR /app

# ----- Layer 2/3: dependency install (cached on pyproject+lock) -----
# README.md is referenced by pyproject.toml's `readme = "README.md"`
# field, so hatchling needs it present even for a deps-only sync.
# UV_SYNC_EXTRAS selects which optional backends are installed. The default
# builds the slim image (core + the light operational extras: kubernetes,
# docker, channels, lance, s3); it drops the multi-GB huggingface torch stack. BootstrapRunner self-skips dep-backed default providers
# whose extra is absent, so it boots cleanly. Build the batteries-included
# image with:
#   --build-arg UV_SYNC_EXTRAS="--extra full"
# (not --all-extras: the runner extra is for remote machines and needs runtime/, which this image does not copy)
ARG UV_SYNC_EXTRAS="--extra kubernetes --extra docker --extra channels --extra lance --extra s3"
COPY pyproject.toml uv.lock README.md ./
RUN uv sync ${UV_SYNC_EXTRAS} --frozen --no-install-project --no-dev

# ----- Layer 4: project source -----
# The platform wiki no longer ships in this repository (task 3.2 step B): it
# lives in primerhq/primer-wiki, cloned here at build time. Only its pages/
# tree lands in the image, under docs/wiki where resolve_wiki_dir() finds it
# (the same path scripts/fetch_wiki.sh fills in a checkout); the repository's
# .git, README and scripts never do. The base stage already installs git
# (required by primer/workspace/local/state.py), so the clone needs nothing new.
COPY primer ./primer
# hatch_build.py: pyproject.toml's custom build hook (force-includes the wiki
# into a standard build). Layer 5 below installs the project itself, which
# runs hatchling and so needs this file on disk; it lives here, not in layer
# 2/3, so editing the hook does not bust the dependency-only sync's cache.
COPY hatch_build.py ./
ARG PRIMER_WIKI_REPO=https://github.com/primerhq/primer-wiki.git
ARG PRIMER_WIKI_REF=main
RUN git clone --depth 1 --branch "${PRIMER_WIKI_REF}" -- "${PRIMER_WIKI_REPO}" /tmp/primer-wiki \
    && mkdir -p /app/docs \
    && cp -R /tmp/primer-wiki/pages /app/docs/wiki \
    && rm -rf /tmp/primer-wiki
# The canvas frame source and the script that artifact pages load.
COPY ui ./ui
# The console build (see the web-builder stage above). Copied next to
# the source because this image installs the project editable: the SPA is
# served from the repo-root web/dist path, not from a packaged copy.
COPY --from=web-builder /web/dist /app/web/dist
COPY docker/primer/entrypoint.sh /usr/local/bin/primer-entrypoint.sh
RUN chmod +x /usr/local/bin/primer-entrypoint.sh

# ----- Layer 5: install the project itself -----
# Editable install (uv default) so /app/primer is the live tree -
# necessary for the console mount's `_UI_DIR` path math.
RUN uv sync ${UV_SYNC_EXTRAS} --frozen --no-dev

# ----- Baked tokenizer vocabularies (see the tokenizer-vocab stage above) -----
# Deliberately AFTER both uv sync layers, so that no change to the bake script or
# the pins can invalidate the dependency install (layer 3, the slow one). What it
# does cost: vocab_pins.py lives under primer/, so a pins change also invalidates
# layers 4 and 5 (the fast ones), and any source edit re-runs the instructions
# below; they are cheap (a few MB of COPY and a hash check). The check re-verifies
# the bytes in THIS stage's filesystem, so a bad COPY fails the build; the same
# command works inside a running container as a readiness check.
COPY --from=tokenizer-vocab /opt/primer/tiktoken-cache /opt/primer/tiktoken-cache
COPY --from=tokenizer-vocab /bake /opt/primer/bake
ENV TIKTOKEN_CACHE_DIR=/opt/primer/tiktoken-cache
RUN python3 /opt/primer/bake/bake_tokenizers.py --check

EXPOSE 8000

# Health: the FastAPI app exposes /v1/health. Honour PRIMER_PORT (compose sets
# 8765; a bare `docker run` defaults to 8000) so the check follows the server.
# curl -f only checks the HTTP status. /v1/health's `status` field is a
# fixed Literal["ok"] and the route always returns 200 even with a dead
# (alive=false) or degraded (in-memory scheduler under a multi-process
# runtime_mode) scheduler - so the status code alone certifies nothing.
# python3 is already on PATH (this is the app's own venv); reuse it to
# fetch and assert on the body instead of adding a new dependency (jq).
# With PRIMER_TLS_CERT_FILE in the environment it asks over https (tls_cert_file in a config file alone does not count). It
# does not check the certificate, which seldom carries the loopback address.
HEALTHCHECK --interval=10s --timeout=5s --start-period=20s --retries=6 \
    CMD python3 -c "import json,ssl,sys,urllib.request; d=json.load(urllib.request.urlopen('http${PRIMER_TLS_CERT_FILE:+s}://127.0.0.1:${PRIMER_PORT:-8000}/v1/health', timeout=4, context=ssl._create_unverified_context())); s=d.get('scheduler',{}); sys.exit(0 if s.get('alive') is True and s.get('degraded') is False else 1)"

# Entrypoint renders /app/config.yaml from PRIMER_* env vars, then
# exec's CMD. The primer CLI requires --config; the rendered file is
# always used.
#
# It runs under tini (exec form, so tini and not a shell is PID 1 and gets
# the signals, which it forwards to the entrypoint and so to primer).
# tini reaps the orphans reparented to PID 1. `-s` registers it as a child
# subreaper when it is NOT PID 1 (Docker's own `--init`, or a pod with a
# shared process namespace, puts another init above it), so it reaps either
# way. A Kubernetes `command:` or a compose `entrypoint:` replaces the
# ENTRYPOINT and so bypasses tini; a Kubernetes `args:` or a compose
# `command:` replaces only CMD, and keeps it.
ENTRYPOINT ["/usr/bin/tini", "-s", "--", "/usr/local/bin/primer-entrypoint.sh"]

# Default command. Override at `podman run` time or via compose
# `command:` if you want a non-worker process (e.g. `primer api
# --no-worker` for an API-only node, or `primer worker` alone). Default
# is api+worker (single-process).
CMD ["primer", "api", "--config", "/app/config.yaml"]

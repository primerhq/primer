# Workspace runtime base image.
#
# Every release publishes this image as ghcr.io/primerhq/primer-runtime:<version>, for linux/amd64 and linux/arm64, and it is
# the image a Docker workspace template runs when it names none.
#
# Build:
#   docker build -t primer-runtime runtime/
#   docker build -t primer-runtime-browser --target browser runtime/   (the same with a browser, see below)
#
# Run (minimal):
#   docker run --rm -e PRIMER_RUNTIME_TOKEN=<secret> \
#              -p 5959:5959 primer-runtime
#
# Workspace templates extend this image with:
#   FROM ghcr.io/primerhq/primer-runtime:<your primer version>
#   RUN ...operator-specific deps...
# They must NOT override ENTRYPOINT; run custom init via init_commands after
# .runtime.ready appears.
#
# Protocol dependency:
#   runtime/primer_runtime/protocol.py is a self-contained copy - no primer
#   package needed at container runtime.  Keep it in sync with
#   primer/workspace/runtime/protocol.py on the worker side.

FROM python:3.12-slim AS runtime

LABEL runtime.primer.protocol="1"
LABEL runtime.primer.version="1.0.0"

# git is required by the workspace state repo: every workspace materialise
# initialises a git-backed ``.state`` repo (SandboxStateRepo.initialize) via
# an exec op inside the container, and session/graph history is committed
# there. python:3.12-slim ships without git, so install it (slim base ->
# apt). Without it, materialise hangs on a missing-binary exec failure.
#
# tini is the init the ENTRYPOINT runs the runtime under (see below): without
# one, the runtime is PID 1, which never wait()s for the processes reparented
# to it, so every process an exec left behind that later dies stays a zombie
# for the life of the container.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git tini \
    && rm -rf /var/lib/apt/lists/*

# Install runtime in its own directory so workspace files are not mixed in.
WORKDIR /opt/primer-runtime
COPY pyproject.toml README.md ./
COPY primer_runtime/ ./primer_runtime/

# Install runtime package and its deps.  Using `pip install .` installs
# primer_runtime into site-packages so it is importable from any cwd.
# watchfiles ships with pre-built wheels for linux/amd64 and linux/arm64 so
# no Rust toolchain is required.
RUN pip install --no-cache-dir aiohttp watchfiles pydantic "regex>=2026.9.3" && \
    pip install --no-cache-dir --no-deps .

# Workspace dir - the real workspace is mounted by `docker run -v`; this
# fallback ensures the directory exists if no volume is provided.
#
# Mode 0777 so the runtime can write here regardless of the UID the
# container is launched under. The container backend runs the runtime as
# the host UID (ContainerWorkspaceBackend.create -> user=_host_uid_gid()),
# and Docker initialises a fresh named volume mounted at /workspace from
# this image directory's contents + ownership + mode. Without a writable
# mode the (root-owned) volume is unwritable by a non-root UID and the
# runtime crashes writing its readiness marker. World-writable is safe:
# /workspace is the isolated per-workspace sandbox tree.
#
# This baked mode covers the default /workspace only. For a fresh volume at
# a custom workdir, the Docker adapter uses a one-shot root chmod helper only
# after a private per-create label proves it owns that volume. It never
# initializes or relabels an existing named volume.
RUN mkdir -p /workspace && chmod 0777 /workspace

# Switch cwd to /workspace so relative paths in ops resolve correctly.
WORKDIR /workspace

EXPOSE 5959

# Exec form, so tini and not a shell is PID 1 and gets the signals, which it
# forwards to the runtime. tini reaps the orphans reparented to PID 1; `-s`
# registers it as a child subreaper when it is NOT PID 1 (Docker's own `--init`,
# or a pod with a shared process namespace, puts another init above it), so it
# reaps either way. A Kubernetes `command:` replaces this ENTRYPOINT (the k8s
# backend always sets one), so the pod gets its reaping from a shared process
# namespace instead (primer/workspace/k8s/backend.py).
ENTRYPOINT ["/usr/bin/tini", "-s", "--", "python", "-m", "primer_runtime.server"]


# The same image with a browser, published as ghcr.io/primerhq/primer-runtime-browser:<version>. The version of
# agent-browser is the one the end-to-end job installs (.github/workflows/e2e.yml).
FROM scratch AS agent-browser-amd64
ADD --checksum=sha256:1ef2edd9df1c5522ccc9b2d68ce3469e17815205025ca41929aee6291a74f7a6 \
    https://registry.npmjs.org/@agent-browser/cli-linux-x64-gnu/-/cli-linux-x64-gnu-0.45.1.tgz /tool.tgz

FROM scratch AS agent-browser-arm64
ADD --checksum=sha256:1d3443581d2c1e6d8e25841235c8c32c22e4a6beb14be83df0400f4148e100a0 \
    https://registry.npmjs.org/@agent-browser/cli-linux-arm64-gnu/-/cli-linux-arm64-gnu-0.45.1.tgz /tool.tgz

FROM agent-browser-${TARGETARCH} AS agent-browser

FROM runtime AS browser
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        chromium fonts-noto-core fonts-noto-cjk fonts-noto-color-emoji procps \
    && rm -rf /var/lib/apt/lists/*
RUN --mount=from=agent-browser,target=/tool \
    tar -xzf /tool/tool.tgz -C /usr/local/bin --strip-components=2 --no-same-owner package/bin/agent-browser \
    && chmod 0755 /usr/local/bin/agent-browser \
    && agent-browser --version
# The container is the wall around the page: Chromium's own sandbox needs rights that a container does not get, and
# /dev/shm is only 64 MB there.
# primer runs the container as its own user, who has no account and so no home in here; Chromium needs one it can write.
ENV HOME=/tmp \
    AGENT_BROWSER_EXECUTABLE_PATH=/usr/bin/chromium \
    AGENT_BROWSER_ARGS=--no-sandbox,--disable-dev-shm-usage

# Last, so a build without --target gives the plain image.
FROM runtime

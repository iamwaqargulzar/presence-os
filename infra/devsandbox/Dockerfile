# Build from the repository root on the amd64 Worker VM. Independently verify
# the release archive digests, then supply all three hex SHA-256 values at build time:
# docker build -f infra/devsandbox/Dockerfile -t presence/dev-worker:v1 \
#   --build-arg UV_SHA256=<uv-sha256> --build-arg PNPM_SHA256=<pnpm-sha256> --build-arg NODE_SHA256=<node-sha256> .
FROM debian:trixie-slim@sha256:110eb7328fd5fe79e6ffe98b9049db1d444f645f6978f5b3575aefdf998d4dea

ARG PYTHON_VERSION=3.15.2
ARG UV_VERSION=0.13.10
ARG PNPM_VERSION=12.23.0
ARG NODE_VERSION=26.13.1
ARG UV_SHA256
ARG PNPM_SHA256
ARG NODE_SHA256
ENV UV_PYTHON_INSTALL_DIR=/opt/presence/python \
    PATH=/opt/presence/node/bin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

RUN set -eu; \
    : "${UV_SHA256:?supply the verified uv archive SHA-256}" \
      "${PNPM_SHA256:?supply the verified pnpm archive SHA-256}" \
      "${NODE_SHA256:?supply the verified Node.js archive SHA-256}"; \
    for digest in "$UV_SHA256" "$PNPM_SHA256" "$NODE_SHA256"; do \
        test "${#digest}" -eq 64; \
        case "$digest" in *[!a-fA-F0-9]*) exit 1 ;; esac; \
    done; \
    test "$(dpkg --print-architecture)" = amd64; \
    apt-get update; \
    apt-get install -y --no-install-recommends ca-certificates git make python3 curl bash ripgrep xz-utils; \
    rm -rf /var/lib/apt/lists/*; \
    curl -fsSL --proto '=https' -o /tmp/uv.tar.gz \
        "https://github.com/astral-sh/uv/releases/download/${UV_VERSION}/uv-x86_64-unknown-linux-gnu.tar.gz"; \
    curl -fsSL --proto '=https' -o /tmp/pnpm.tar.gz \
        "https://github.com/pnpm/pnpm/releases/download/v${PNPM_VERSION}/pnpm-linux-x64.tar.gz"; \
    curl -fsSL --proto '=https' -o /tmp/node.tar.xz \
        "https://nodejs.org/download/release/v${NODE_VERSION}/node-v${NODE_VERSION}-linux-x64.tar.xz"; \
    printf '%s  %s\n' \
        "$UV_SHA256" /tmp/uv.tar.gz \
        "$PNPM_SHA256" /tmp/pnpm.tar.gz \
        "$NODE_SHA256" /tmp/node.tar.xz | sha256sum --check --strict -; \
    tar -xzf /tmp/uv.tar.gz -C /usr/local/bin --strip-components=1 uv-x86_64-unknown-linux-gnu/uv; \
    tar -xzf /tmp/pnpm.tar.gz -C /usr/local/bin pnpm; \
    mkdir -p /opt/presence/node /opt/presence/python; \
    tar -xJf /tmp/node.tar.xz -C /opt/presence/node --strip-components=1; \
    rm -f /tmp/uv.tar.gz /tmp/pnpm.tar.gz /tmp/node.tar.xz; \
    uv python install "${PYTHON_VERSION}"; \
    chmod -R a+rX /opt/presence/python /opt/presence/node; \
    uv --version; \
    pnpm --version; \
    node --version

# Match install.sh so bind-mounted files retain the same numeric ownership.
RUN groupadd --gid 21000 presence-dev \
    && useradd --uid 21001 --gid presence-dev --create-home presence-worker \
    && useradd --uid 21002 --gid presence-dev --create-home presence-gate \
    && chmod 0700 /home/presence-worker /home/presence-gate

COPY --chmod=0444 apps/core/presence_core/devctl/sandbox.py /opt/presence/sandbox.py
COPY --chmod=0444 infra/devsandbox/verify-inside.py /opt/presence/verify-inside.py

USER presence-worker
WORKDIR /workspace

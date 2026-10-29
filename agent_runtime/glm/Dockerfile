# Agent runtime for ZCode (`zcode`), Z.ai's own agent harness for GLM models,
# driven through its headless prompt mode (`zcode -p`), by default from one
# resident host per episode.
#
# Same shape as agent_runtime/kimi/: the vendor harness plus the restricted
# tw-mm client, and nothing from the controller or the task environment.
# Z.ai publishes ZCode's source (zai-org/ZCode, Apache-2.0) but no Linux CLI
# build, so the first stage builds the CLI from a pinned commit, the way the
# repository's README describes (`pnpm --filter @zcode/cli... build`). Only
# the bundled CLI (one file), its built-in provider catalogue and the
# licence notices reach the runtime image.
FROM node:24-bookworm-slim AS zcode-build

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl \
    && rm -rf /var/lib/apt/lists/*
# The pnpm version ZCode's mise.toml pins.
RUN corepack enable && corepack prepare pnpm@10.33.2 --activate

ARG ZCODE_COMMIT=29628c9acdb81b703bbd4080c207a0e7ce5e276e
ARG ZCODE_SHA256=454c01a7b20a059dc2da5eb510efc09d2cc160cc3a95de6620db614fdcc53aba
WORKDIR /src
RUN curl -fsSL -o /tmp/zcode-src.tar.gz "https://codeload.github.com/zai-org/ZCode/tar.gz/${ZCODE_COMMIT}" \
    && echo "${ZCODE_SHA256}  /tmp/zcode-src.tar.gz" | sha256sum -c - \
    && tar xzf /tmp/zcode-src.tar.gz --strip-components=1 -C /src \
    && rm /tmp/zcode-src.tar.gz
# Only the CLI and its workspace dependencies. Install scripts are skipped:
# they fetch Electron and build native modules for the desktop app, none of
# which the bundled CLI uses.
ENV ELECTRON_SKIP_BINARY_DOWNLOAD=1 PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1 HUSKY=0 CI=1
RUN pnpm install --frozen-lockfile --filter "@zcode/cli..." --ignore-scripts \
    && pnpm --filter "@zcode/cli..." build \
    && node apps/zcode-cli/packages/cli/dist/zcode.cjs --version
# The resident host (one ZCode process per episode), bundled from the same
# source with the CLI's own esbuild settings.
COPY agent_runtime/glm/zcode_warm.ts apps/zcode-cli/packages/cli/src/tw-mm-warm.ts
COPY agent_runtime/glm/build_zcode_warm.mjs apps/zcode-cli/packages/cli/scripts/build-tw-mm-warm.mjs
RUN cd apps/zcode-cli/packages/cli && node scripts/build-tw-mm-warm.mjs
RUN mkdir -p /out/provider \
    && cp apps/zcode-cli/packages/cli/dist/zcode.cjs /out/zcode.cjs \
    && cp apps/zcode-cli/packages/cli/dist/zcode-warm.cjs /out/zcode-warm.cjs \
    && cp apps/zcode-cli/packages/cli/dist/provider/zcode-builtin.json /out/provider/zcode-builtin.json \
    && cp apps/zcode-cli/packages/cli/dist/THIRD-PARTY-NOTICES.md LICENSE* NOTICE* /out/

FROM node:24-bookworm-slim AS node

FROM python:3.10-slim

COPY --from=node /usr/local/bin/node /usr/local/bin/node
RUN node --version

RUN groupadd --gid 10001 agent \
    && useradd --uid 10001 --gid 10001 --create-home agent

COPY --from=zcode-build /out /opt/zcode
RUN chmod -R a+rX /opt/zcode && node /opt/zcode/zcode.cjs --version

WORKDIR /build
COPY agent_runtime/glm/pyproject.toml ./pyproject.toml
COPY agent_runtime/glm/requirements.txt ./requirements.txt
RUN python -m pip install --no-cache-dir -r requirements.txt

COPY src/tw_mm_agent ./src/tw_mm_agent
COPY src/tw_mm/__init__.py ./src/tw_mm/__init__.py
COPY src/tw_mm/client/__init__.py ./src/tw_mm/client/__init__.py
COPY src/tw_mm/client/http_client.py ./src/tw_mm/client/http_client.py
COPY src/tw_mm/cli/__init__.py ./src/tw_mm/cli/__init__.py
COPY src/tw_mm/cli/tool_cli.py ./src/tw_mm/cli/tool_cli.py
COPY src/tw_mm/keystrokes.py ./src/tw_mm/keystrokes.py
COPY src/tw_mm/tools/__init__.py ./src/tw_mm/tools/__init__.py
COPY src/tw_mm/tools/limits.py ./src/tw_mm/tools/limits.py
COPY src/tw_mm/tools/models.py ./src/tw_mm/tools/models.py
COPY src/tw_mm/tools/schemas.py ./src/tw_mm/tools/schemas.py

RUN python -m pip install --no-cache-dir --no-deps . \
    && rm -rf /build

# The outbound allow-list every zcode process preloads.
COPY agent_runtime/glm/egress_guard.cjs /opt/tw-mm/egress_guard.cjs
# Fail the build rather than every episode if this ZCode build offers a tool,
# runs another model, drops the AGENTS.md rules, stops inlining images,
# loses the session on resume or contacts anything but the model endpoint.
# Runs three turns of one session through each transport (exec and the warm
# host) against a local fake endpoint as the agent user; nothing leaves the
# container.
COPY agent_runtime/glm/build_check.py /tmp/build_check.py
RUN chmod 0644 /tmp/build_check.py /opt/tw-mm/egress_guard.cjs
USER 10001:10001
RUN python /tmp/build_check.py
USER root
RUN rm -f /tmp/build_check.py \
    && rm -rf /home/agent/.zcode /home/agent/.cache \
    && mkdir -p /workspace \
    && chown -R 10001:10001 /workspace /home/agent

ARG SOURCE_DIGEST=unknown
LABEL org.terminalworld-mm.role="agent" \
      org.terminalworld-mm.provider="glm" \
      org.terminalworld-mm.source-digest="${SOURCE_DIGEST}"

ENV HOME=/home/agent \
    ZCODE_DATA_BASE_DIR=/home/agent \
    ZCODE_MODEL_TELEMETRY_ENABLED=0 \
    DO_NOT_TRACK=1

USER 10001:10001
WORKDIR /workspace
ENTRYPOINT ["tw-mm-glm-agent"]

# Agent runtime for DeepSeek Harness (dsh), reached through the official
# deepseek-harness-sdk Python package and its bundled dsh executable.
#
# Same shape as agent_runtime/ (Codex), agent_runtime/claude/ and
# agent_runtime/antigravity/: the vendor SDK plus the restricted tw-mm
# client, and nothing from the controller or the task environment. The
# runtime wheel ships dsh as a self-contained Node executable, so the image
# needs no Node.js install.
FROM python:3.10-slim

RUN groupadd --gid 10001 agent \
    && useradd --uid 10001 --gid 10001 --create-home agent

WORKDIR /build
COPY agent_runtime/deepseek/pyproject.toml ./pyproject.toml
COPY agent_runtime/deepseek/requirements.txt ./requirements.txt
# The SDK is still a pre-release; --pre lets pip honour the exact pin.
RUN python -m pip install --no-cache-dir --pre -r requirements.txt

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

# Since 0.2.1 dsh also loads native bindings through
# node-addon-native-custom-loader, which copies each one to
# $NARB_NATIVE_CACHE_DIR (default: under os.tmpdir()) and loads it from there.
# The agent container's /tmp is a noexec tmpfs, so the cache lives in the
# image, is filled by the build check below and is only read at run time
# (a cached binding whose digest matches is loaded in place).
ENV NARB_NATIVE_CACHE_DIR=/home/agent/.cache/narb

# Fail the build rather than every episode if the bundled runtime is
# missing or the sealed profile no longer composes, boots, seals its requests
# or resumes a session. The boot also makes dsh unpack its native addons into
# /home/agent/.cache/pkg and $NARB_NATIVE_CACHE_DIR, which the read-only,
# noexec-tmpfs agent container could not do at run time; the populated caches
# ship in the image, owned by the agent user.
COPY agent_runtime/deepseek/build_check.py /tmp/build_check.py
RUN HOME=/home/agent python /tmp/build_check.py \
    && rm -f /tmp/build_check.py

RUN mkdir -p /workspace /home/agent/.dsh \
    && chown -R 10001:10001 /workspace /home/agent

ARG SOURCE_DIGEST=unknown
LABEL org.terminalworld-mm.role="agent" \
      org.terminalworld-mm.provider="deepseek" \
      org.terminalworld-mm.source-digest="${SOURCE_DIGEST}"

USER 10001:10001
WORKDIR /workspace
ENTRYPOINT ["tw-mm-deepseek-agent"]

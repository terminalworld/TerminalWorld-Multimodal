FROM python:3.10-slim

RUN groupadd --gid 10001 agent \
    && useradd --uid 10001 --gid 10001 --create-home agent

WORKDIR /build
COPY agent_runtime/claude/pyproject.toml ./pyproject.toml
COPY agent_runtime/claude/requirements.txt ./requirements.txt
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

RUN mkdir -p /workspace /home/agent/.claude \
    && chown -R 10001:10001 /workspace /home/agent

ARG SOURCE_DIGEST=unknown
LABEL org.terminalworld-mm.role="agent" \
      org.terminalworld-mm.provider="claude_code" \
      org.terminalworld-mm.source-digest="${SOURCE_DIGEST}"

USER 10001:10001
WORKDIR /workspace
ENTRYPOINT ["tw-mm-claude-code-agent"]

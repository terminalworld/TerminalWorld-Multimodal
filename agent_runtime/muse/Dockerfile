# Agent runtime for Muse Code (`muse`), Meta's own coding-agent harness,
# driven through its MSP session host (`muse serve`).
#
# Same shape as agent_runtime/kimi/: the vendor harness plus the restricted
# tw-mm client, and nothing from the controller or the task environment.
# Muse Code is one statically linked binary. Meta's installer sets up a
# launcher that updates itself hourly; the image instead fetches the one
# release whose containment build_check.py verifies, checks it against the
# sha256 in Meta's release manifest, and runs it directly, so it never
# updates.
FROM python:3.12-slim-bookworm

RUN groupadd --gid 10001 agent \
    && useradd --uid 10001 --gid 10001 --create-home agent

ARG MUSE_VERSION=1.4.10-R6427.1
ARG MUSE_SHA256=decefc0fb33c48ee43419c3e72ac2dbc781743868611074c7292807f5960dfcf
# (No heredoc: the image builder may use Docker's classic builder.)
RUN python -c "import hashlib, os, urllib.request; \
url = 'https://lookaside.facebook.com/lookaside/muse/download/?channel=muse&version=' \
      + os.environ['MUSE_VERSION'] + '&file=muse-x86-linux'; \
data = urllib.request.urlopen(url, timeout=600).read(); \
actual = hashlib.sha256(data).hexdigest(); \
assert actual == os.environ['MUSE_SHA256'], 'muse binary sha256 ' + actual; \
open('/usr/local/bin/muse', 'wb').write(data)" \
    && chmod 0755 /usr/local/bin/muse \
    && muse --version

WORKDIR /build
COPY agent_runtime/muse/pyproject.toml ./pyproject.toml
COPY agent_runtime/muse/requirements.txt ./requirements.txt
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

# Fail the build rather than every episode if this Muse release brings a
# tool or a reminder agent back, drops the appended rules, stops inlining
# images, loses the session on resume or answers with another model. Runs
# three turns of one MSP session (one after a process restart) against a
# local fake endpoint as the agent user, in the same read-only,
# capability-free posture as an episode; nothing leaves the container.
COPY agent_runtime/muse/build_check.py /tmp/build_check.py
RUN chmod 0644 /tmp/build_check.py
USER 10001:10001
RUN python /tmp/build_check.py
USER root
RUN rm -f /tmp/build_check.py \
    && mkdir -p /workspace \
    && find /home/agent -mindepth 1 -delete \
    && chown -R 10001:10001 /workspace /home/agent

ARG SOURCE_DIGEST=unknown
LABEL org.terminalworld-mm.role="agent" \
      org.terminalworld-mm.provider="muse" \
      org.terminalworld-mm.source-digest="${SOURCE_DIGEST}"

ENV HOME=/home/agent \
    DO_NOT_TRACK=1

USER 10001:10001
WORKDIR /workspace
ENTRYPOINT ["tw-mm-muse-agent"]

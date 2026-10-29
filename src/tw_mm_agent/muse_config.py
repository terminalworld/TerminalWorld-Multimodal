"""The sealed Muse Code (``muse``) host for one episode.

``muse serve`` is Muse Code's session host over stdio (MSP: JSON-RPC 2.0,
one JSON object per line), the surface Meta's own SDKs drive. Its posture --
tools, reminder agents, telemetry, the appended rules -- is fixed by its
command line for the life of the process, so this module builds that command
line. Kept separate from the runtime so the image build check starts exactly
the host an episode will use.

Tool containment, checked against the requests ``muse serve`` 1.4.10 actually
sends (captured offline against a fake Meta Responses endpoint):

* ``-c run.toolset=[]`` leaves the main conversation without any tool: its
  requests carry no ``tools`` field at all (without it they offer
  ``workflow``, ``read_file``, ``search``, ``web_fetch``, ``web_search``,
  ``monitor``, the cron, goal, memory and todo tools and more);
* ``-c run.reminder_roster=[]`` removes Muse's reminder observers (goal,
  verify and skill reminders: background model calls, each with its own
  decision tool, 24 of 26 requests in a two-turn probe without it);
* ``--disable-shell``, ``--disable-write`` and ``--disable-request-user-input``
  withhold the shell, workspace writes and user questions a second time;
* no MCP server is configured (``config.mcpServers: {}`` on
  ``session/start``), contributor mode is off (Meta trains on contributor
  traffic), telemetry is off, and the runtime refuses any tool, shell,
  subagent, workflow or web item and any server-initiated request.
"""

from __future__ import annotations

import json
import re


# The release the containment and the MSP contract were verified against,
# and its linux x86_64 binary's sha256 from Meta's release manifest.
MUSE_VERSION = "1.4.10-R6427.1"
MUSE_SHA256 = "decefc0fb33c48ee43419c3e72ac2dbc781743868611074c7292807f5960dfcf"

# Muse Wonder (2026-10-12), Meta's most capable model on the Model API.
DEFAULT_MODEL = "muse-wonder-1.0"
DEFAULT_BASE_URL = "https://api.meta.ai/v1"
API_KEY_ENV = "META_API_KEY"
# Contributor variants send the traffic to Meta for training.
CONTRIBUTOR_SUFFIX = "-contributor"

# MSP client identity: a machine identifier (^[a-z0-9_]+$).
CLIENT_NAME = "tw_mm"
CLIENT_VERSION = "1"

# Item kinds that mean the model acted through Muse rather than through the
# decision object. userMessage, agentMessage, reasoning and compaction are
# the only kinds a sealed turn produces.
FORBIDDEN_ITEM_KINDS: frozenset[str] = frozenset(
    {"toolCall", "userShell", "subagent", "workflow", "webSearch", "monitorFeed",
     "hookRun", "sideChat"}
)

# Environment ``muse serve`` needs on every run, besides HOME and the XDG
# directories.
CLI_ENVIRONMENT = {
    "DO_NOT_TRACK": "1",
}

# USD per 1M tokens (input, cached input, output), Meta's list price read
# 2026-10-16. Muse reports no cost, so the runtime prices every turn.
LIST_PRICES = {
    "muse-wonder-1.0": (4.00, 0.20, 20.00),
    "muse-spark-1.3": (1.25, 0.15, 4.25),
}
LIST_PRICES_DATE = "2026-10-16"

# What one Muse request carries, measured on muse serve 1.4.10 against a fake
# endpoint: the newest images that fit both 50 images and 64 MiB of base64
# image data; every older image is left out of the request, one image at a
# time, without a word to the model (the ``[Image #n]`` tag stays in the
# text). The cut is a pure function of the history, so a new process makes
# the same one.
REQUEST_IMAGE_LIMIT = 50
REQUEST_IMAGE_BYTE_CAP = 64 * 2**20
# MSP refuses an inbound line over 10 MiB (``inputTooLarge``), and images
# travel inline in ``turn/start`` (``media/upload`` takes only video), so one
# observation's images must leave room for its text within that line.
MSP_INBOUND_LINE_LIMIT = 10 * 2**20
MESSAGE_BYTE_BUDGET = 9 * 2**20

# Where Muse keeps one session under the runtime's HOME (XDG_DATA_HOME is
# HOME/.local/share): .local/share/muse/sessions/<yyyy>/<mm>/<dd>/<session
# id>/ -- the session log
# (session.jsonl), the images it retains (input-assets/) and its SQLite
# side stores. A fresh home resumes with the history and images intact from
# that directory alone; without input-assets/ session/resume is refused
# (RetainedInputAssetUnavailable).
SESSION_DIR_GLOB = ".local/share/muse/sessions/*/*/*/{session_id}"

# What Muse feeds back to the model for a function call the request did not
# declare (it declares none): the call never ran. A turn interrupted at it
# ends ``cancelled`` before the next model request.
UNKNOWN_TOOL_OUTPUT = re.compile(
    r"tool unavailable: unknown tool `(?P<tool>[^`]+)`\. Session tool ids: \(none\)"
)


def list_prices(model: str) -> tuple[float, float, float] | None:
    return LIST_PRICES.get(model)


def turn_cost_usd(model: str, usage: dict[str, int] | None) -> float | None:
    """The list-price cost of one turn's tokens (``input_tokens`` includes
    the cache reads counted in ``cached_input_tokens``)."""
    prices = list_prices(model)
    if prices is None or not usage:
        return None
    cached = usage.get("cached_input_tokens", 0)
    uncached = max(usage.get("input_tokens", 0) - cached, 0)
    input_price, cached_price, output_price = prices
    return (uncached * input_price + cached * cached_price + usage.get("output_tokens", 0) * output_price) / 1e6


def check_model(model: str) -> str:
    if model.endswith(CONTRIBUTOR_SUFFIX):
        raise ValueError(
            f"{model!r} is a contributor variant: Meta trains on its inputs and "
            "outputs, which would leak task content. Use the standard model."
        )
    return model


def serve_argv(
    cli: str,
    *,
    model: str,
    developer_prompt: str,
    base_url: str | None = None,
) -> list[str]:
    """The ``muse serve`` command line of one episode.

    ``developer_prompt`` is Muse's ``run.developer_prompt`` setting: it opens
    the developer message that follows Muse Code's own system instructions,
    so the TerminalWorld rules come after the vendor prompt, as Codex takes
    them as developer instructions.
    """
    if not developer_prompt.strip():
        raise ValueError("developer_prompt must be non-empty")
    argv = [
        cli, "serve",
        "--provider", "meta",
        "--model", check_model(model),
        "--contributor-mode", "off",
        "--disable-shell",
        "--disable-write",
        "--disable-request-user-input",
        "-c", "run.toolset=[]",
        "-c", "run.reminder_roster=[]",
        "-c", "telemetry.enabled=false",
        "-c", "context.foreign_personal_rules=false",
        "-c", "context.foreign_personal_skills=false",
        "-c", f"run.developer_prompt={json.dumps(developer_prompt)}",
    ]
    if base_url:
        argv += ["-c", f"endpoint_transport.base_url={json.dumps(base_url)}"]
    return argv

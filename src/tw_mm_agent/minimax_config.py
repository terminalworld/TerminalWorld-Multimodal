"""The sealed MiniMax Code (``mcode``) configuration for one episode.

``mcode exec`` reads its provider, model and capability switches from
``config.yaml`` in its data directory (``MINIMAX_DATA_DIR``). The runtime
writes that file once per episode, before the first turn, so every turn of
the episode runs the same sealed harness. Kept separate from the runtime so
the image build check renders exactly the file an episode will use.

Tool containment has two layers, both checked against the request mcode
actually sends (captured offline for ``@minimax-ai/code`` 0.6.3):

* ``MAVIS_LOCAL_RUNTIME_DISABLE_TOOLS=1`` in the CLI's environment removes
  every tool from the model request (the request carries no ``tools`` field);
* the ``agents.default`` capability block below switches off the built-in
  tools, Matrix media tools, skills, delegation, web search and the goal
  tools on its own (``task_query`` stays listed only because an allow-list
  without one of the task-control ids gets all three added back).

Either layer alone yields no shell, file, web or subagent tool; together they
survive a change to one of them. The runtime still refuses any native tool
call it sees in the event stream.
"""

from __future__ import annotations

import json


# The version the containment and the event contract were verified against.
MCODE_VERSION = "0.6.3"

DEFAULT_MODEL = "MiniMax-M3.1-Flash"
# Models whose mcode catalog entry declares image input. M2.x is text-only:
# mcode would demote attached images to a path note the model cannot open.
VISION_MODELS: frozenset[str] = frozenset({
    "MiniMax-M3", "MiniMax-M3.1-Flash", "MiniMax-M3.1-Flash-Preview",
})

# How many images one message may carry. mcode inlines at most the model's
# ``max_attachments_count`` from MiniMax's remote model catalog (which mcode
# fetches on every run and caches in config.yaml); any further attachment
# reaches the model only as a file path, which it has no tool to open here.
# M3 and Preview were checked on 2026-10-06, GA Flash on 2026-10-27.
# The runtime reads the live catalog after the first turn and never goes
# above it, so a lower remote value wins; a model not listed here gets the
# fallback.
IMAGES_PER_MESSAGE: dict[str, int] = {
    "MiniMax-M3": 9,
    "MiniMax-M3.1-Flash": 4,
    "MiniMax-M3.1-Flash-Preview": 4,
}
FALLBACK_IMAGES_PER_MESSAGE = 4
# What mcode itself applies while it has no remote catalog (offline, or the
# fetch failed): the catalog bundled with mcode 0.6.3 says 4 for both M3s.
BUNDLED_CATALOG_IMAGES_PER_MESSAGE = 4
# ``mcode exec`` refuses more than this many --file attachments outright.
EXEC_MAX_FILES = 10

# The official endpoint mcode uses for a MiniMax API key outside mainland
# China; ``https://api.minimaxi.com/anthropic`` serves China accounts.
DEFAULT_BASE_URL = "https://api.minimax.io/anthropic"

# Environment the CLI needs on every turn, besides MINIMAX_DATA_DIR and HOME.
CLI_ENVIRONMENT = {
    "MAVIS_LOCAL_RUNTIME_DISABLE_TOOLS": "1",
    "MCODE_DISABLE_TELEMETRY": "1",
    "DO_NOT_TRACK": "1",
}


def model_supports_images(model: str) -> bool:
    return model in VISION_MODELS


def images_per_message(model: str) -> int:
    return min(IMAGES_PER_MESSAGE.get(model, FALLBACK_IMAGES_PER_MESSAGE), EXEC_MAX_FILES)


def catalog_images_per_message(config_text: str, model: str) -> int | None:
    """``max_attachments_count`` of ``model`` in mcode's cached remote catalog.

    mcode writes the catalog it fetched into ``provider.minimax.models`` of
    its config.yaml. None when the catalog is absent (offline) or does not
    state a limit for the model.
    """
    import yaml

    try:
        config = yaml.safe_load(config_text) or {}
        models = config["provider"]["minimax"]["models"]
        value = models[model]["capabilities"]["max_attachments_count"]
    except (yaml.YAMLError, KeyError, TypeError):
        return None
    try:
        count = int(value)
    except (TypeError, ValueError):
        return None
    return count if count > 0 else None


def _scalar(value: str) -> str:
    # A JSON string is a valid YAML double-quoted scalar.
    return json.dumps(value)


def render_config(*, api_key: str, model: str, base_url: str | None = None) -> str:
    """The episode's ``config.yaml``.

    ``minimax_api`` is mcode's own MiniMax API-key provider (the route
    ``mcode provider set-minimax-key`` writes), so requests go through the
    harness's first-party MiniMax path, not a BYOK custom provider.
    """
    if not api_key:
        raise ValueError("api_key must be non-empty")
    if not model:
        raise ValueError("model must be non-empty")
    lines = [
        f"defaultModel: {_scalar('minimax/' + model)}",
        "minimaxModelSource: minimax_api_key",
        "minimax_api:",
        f"  apiKey: {_scalar(api_key)}",
        f"  baseURL: {_scalar(base_url or DEFAULT_BASE_URL)}",
        # Benchmark episodes are neither telemetry nor training data.
        "telemetry:",
        "  enabled: false",
        "  metrics: false",
        "  diagnostics: false",
        "dataContribution:",
        "  enabled: false",
        "memory:",
        "  enabled: false",
        # A resident runtime otherwise asks the model for a session title in
        # the background: an extra request, with a title tool of its own.
        "sessionTitle:",
        "  enabled: false",
        "agents:",
        "  default:",
        "    persona:",
        "      enabled: false",
        "    tools: [task_query]",
        "    builtinTools: []",
        "    skills: []",
        "    features:",
        "      mavis: false",
        "      delegation: false",
        "      webSearch: false",
        "beta:",
        "  threadGoal: false",
        "  mcodeTools: false",
        "  autoMemory: false",
        "  skillEvolve: false",
        "  skillProposal: false",
    ]
    return "\n".join(lines) + "\n"

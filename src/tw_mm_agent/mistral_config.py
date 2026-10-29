"""The sealed Mistral Vibe (``vibe``) configuration for one episode.

``vibe-acp`` reads its providers, models and switches from ``config.toml``
in its home (``VIBE_HOME``) and appends ``$VIBE_HOME/AGENTS.md`` to its own
system prompt as user-level instructions. The runtime writes both once per
episode, before the first turn, so every turn runs the same sealed harness.
Kept separate from the runtime so the image build check renders exactly the
files an episode will use.

Vibe 2.26.1 ships two agent loops. The default "unified harness" (a native
extension) always offers its core tools -- ``bash``, ``read_file``,
``write_file``, ``edit``, ``run_typescript``, ``skill`` and
``search_tool_functions`` -- whatever ``enabled_tools``/``disabled_tools``
say: those filters reach only the tools Vibe provides from Python (captured
offline: seven tools in every request with ``disabled_tools = ["re:.*"]``).
The Python agent loop, still shipped and selected with ``--legacy-harness``,
applies the filters to every tool, so with the configuration below its
requests carry no tool at all (``"tools": null``). The episode therefore runs
``vibe-acp --legacy-harness``: Vibe's own loop, prompt, retries, compaction
and image handling, with nothing to call.

Tool containment, checked against the requests ``vibe-acp --legacy-harness``
actually sends (captured offline for ``mistral-vibe`` 2.26.1):

* ``enabled_tools`` names a tool that does not exist, so the allow-list
  admits nothing, and ``disabled_tools = ["re:.*"]`` removes every name
  again: either layer alone leaves no tool;
* subagents, background processes, connectors, MCP servers and the managed
  shell are switched off, and the session is opened with ``mcpServers: []``;
* the organisation-managed config layer Vibe fetches from its own server at
  start-up (``/api/v1/code/managed-config``), which would override this
  file, cannot arrive: Vibe's server URL points at a closed loopback port.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import urlparse


# The version the containment and the ACP contract were verified against.
VIBE_VERSION = "2.26.1"
# Vibe's Python agent loop; the default unified harness cannot drop its core
# tools (see the module docstring).
HARNESS_ARGS: tuple[str, ...] = ("--legacy-harness",)

# Mistral Large 4 (v26.10, public preview since 2026-10-06), Mistral's newest
# model. The runtime resolves the id against ``GET /v1/models`` before the
# first turn and pins the canonical id it finds there.
DEFAULT_MODEL = "mistral-large-4"
# Spellings Mistral's own pages use for the same model; tried, in order, only
# when the default is requested and the platform lists it under another id.
DEFAULT_MODEL_SPELLINGS: tuple[str, ...] = ("mistral-large-4", "mistral-large-4-0")
DEFAULT_BASE_URL = "https://api.mistral.ai/v1"

# The provider name Vibe uses for La Plateforme; the Mistral backend speaks
# Mistral's chat completions API (image_url chunks, ``thinking`` chunks).
PROVIDER = "mistral"
API_KEY_ENV = "MISTRAL_API_KEY"
# The episode's model alias inside Vibe.
MODEL_ALIAS = "tw-mm-model"

# An allow-list entry no tool carries, so ``enabled_tools`` admits nothing.
NO_TOOL = "tw-mm-no-tool"
# Where Vibe's own server endpoints point: a closed loopback port.
VIBE_SERVER_SINK = "http://127.0.0.1:9"

# Vibe's thinking levels map onto Mistral's ``reasoning_effort``: "off" sends
# none, every other level sends "high" (``_THINKING_TO_REASONING_EFFORT`` in
# the Mistral backend). Vibe's own default model entry offers exactly these
# two and runs at "high", which is what the episode does unless told
# otherwise.
THINKING_LEVELS: tuple[str, ...] = ("off", "high")
DEFAULT_THINKING = "high"
# Vibe's own default model entry (Medium 3.5, a reasoning model) runs at
# temperature 1.0; used when the platform names no default for the model.
FALLBACK_TEMPERATURE = 1.0

# USD per 1M tokens (input, cached input, output), Mistral's list price for
# Large 4 (read 2026-10-16; the launch sale at half these rates ended about
# 2026-10-19). Keyed by the requested name: the platform's canonical id may
# differ, so ``list_prices`` also tries the id and its aliases. Vibe prices
# its own reported cost with these, and the runtime prices every turn.
LIST_PRICES = {"mistral-large-4": (1.36, 0.14, 4.18)}
LIST_PRICES_DATE = "2026-10-16"

# Environment ``vibe-acp`` needs on every run, besides VIBE_HOME and HOME.
CLI_ENVIRONMENT = {
    "DO_NOT_TRACK": "1",
    "PYTHONDONTWRITEBYTECODE": "1",
}


@dataclass(frozen=True)
class ModelInfo:
    """What Mistral's ``GET /v1/models`` says about one model."""

    model: str
    requested: str
    context_length: int | None
    vision: bool
    aliases: tuple[str, ...] = ()
    temperature: float | None = None
    description: str | None = None
    created: int | None = None
    deprecation: str | None = None
    source: str = "platform"


# Used only when the platform's model list cannot be read; the runtime
# records which source it used.
KNOWN_MODELS: dict[str, ModelInfo] = {
    "mistral-large-4": ModelInfo(
        "mistral-large-4", "mistral-large-4", 1048576, True, source="builtin"
    ),
}


def model_info_from_platform(item: dict, *, requested: str) -> ModelInfo:
    """One entry of Mistral's ``GET /v1/models``."""
    model = item.get("id")
    if not isinstance(model, str) or not model:
        raise ValueError("model entry has no id")
    capabilities = item.get("capabilities") if isinstance(item.get("capabilities"), dict) else {}
    context = item.get("max_context_length")
    temperature = item.get("default_model_temperature")
    created = item.get("created")
    aliases = item.get("aliases") if isinstance(item.get("aliases"), list) else []
    return ModelInfo(
        model=model,
        requested=requested,
        context_length=int(context) if isinstance(context, (int, float)) and context > 0 else None,
        vision=bool(capabilities.get("vision")),
        aliases=tuple(str(a) for a in aliases),
        temperature=float(temperature) if isinstance(temperature, (int, float)) else None,
        description=item.get("description") if isinstance(item.get("description"), str) else None,
        created=int(created) if isinstance(created, int) else None,
        deprecation=item.get("deprecation") if isinstance(item.get("deprecation"), str) else None,
    )


def list_prices(info: ModelInfo) -> tuple[float, float, float] | None:
    """The list price of the episode's model, by its canonical id, the
    requested name or one of its aliases."""
    for name in (info.model, info.requested, *info.aliases):
        if name in LIST_PRICES:
            return LIST_PRICES[name]
    return None


def turn_cost_usd(prices: tuple[float, float, float] | None, usage: dict[str, int] | None) -> float | None:
    """The list-price cost of one turn's tokens (``input_tokens`` includes
    the cache reads counted in ``cached_input_tokens``)."""
    if prices is None or not usage:
        return None
    cached = usage.get("cached_input_tokens", 0)
    uncached = max(usage.get("input_tokens", 0) - cached, 0)
    input_price, cached_price, output_price = prices
    return (uncached * input_price + cached * cached_price + usage.get("output_tokens", 0) * output_price) / 1e6


def find_model_entry(entries: list, model: str) -> dict | None:
    """The entry whose id, or one of whose aliases, is ``model``."""
    for entry in entries:
        if isinstance(entry, dict) and entry.get("id") == model:
            return entry
    for entry in entries:
        aliases = entry.get("aliases") if isinstance(entry, dict) else None
        if isinstance(aliases, list) and model in aliases:
            return entry
    return None


def _toml_string(value: str) -> str:
    # A JSON string is a valid TOML basic string.
    return json.dumps(value)


def _toml_list(values: list[str] | tuple[str, ...]) -> str:
    return "[" + ", ".join(_toml_string(v) for v in values) + "]"


def check_effort(effort: str | None) -> str:
    """The Vibe thinking level for ``--effort`` (default: Vibe's own "high")."""
    if effort is None:
        return DEFAULT_THINKING
    if effort not in THINKING_LEVELS:
        raise ValueError(f"effort {effort!r} is not one of {list(THINKING_LEVELS)}")
    return effort


def render_config(
    *,
    info: ModelInfo,
    base_url: str | None = None,
    effort: str | None = None,
) -> str:
    """The episode's ``config.toml``.

    The API key is not in it: Vibe reads it from ``MISTRAL_API_KEY`` in the
    process environment, which only the ``vibe-acp`` process receives.
    """
    url = base_url or DEFAULT_BASE_URL
    thinking = check_effort(effort)
    input_price, cached_price, output_price = list_prices(info) or (0.0, 0.0, 0.0)
    temperature = info.temperature if info.temperature is not None else FALLBACK_TEMPERATURE
    lines = [
        f"active_model = {_toml_string(MODEL_ALIAS)}",
        f"enabled_tools = {_toml_list([NO_TOOL])}",
        f"disabled_tools = {_toml_list(['re:.*'])}",
        "enable_subagents = false",
        "enable_background_processes = false",
        "enable_connectors = false",
        "managed_shell_tools_enabled = false",
        "mcp_servers = []",
        # Benchmark episodes are not telemetry and need no update checks,
        # desktop notifications or remote experiment flags.
        "enable_telemetry = false",
        "enable_otel = false",
        "enable_update_checks = false",
        "enable_auto_update = false",
        "enable_notifications = false",
        "experimental_enable_model_catalog = false",
        "experimental_enable_registry_skills = false",
        # Vibe's own server (chat.mistral.ai) serves an organisation-managed
        # config layer that overrides this file -- tools included -- plus
        # session sharing and feedback. Pointed at a closed loopback port, the
        # fetch fails at once, which Vibe treats as "no managed config"; the
        # egress guard would refuse it anyway.
        f"vibe_base_url = {_toml_string(VIBE_SERVER_SINK)}",
        f"vibe_code_sessions_base_url = {_toml_string(VIBE_SERVER_SINK)}",
        "",
        "[experiments]",
        "enable = false",
        "",
        "[[providers]]",
        f"name = {_toml_string(PROVIDER)}",
        f"api_base = {_toml_string(url)}",
        f"api_key_env_var = {_toml_string(API_KEY_ENV)}",
        'backend = "mistral"',
        "",
        "[[models]]",
        f"name = {_toml_string(info.model)}",
        f"provider = {_toml_string(PROVIDER)}",
        f"alias = {_toml_string(MODEL_ALIAS)}",
        f"display_name = {_toml_string(info.model)}",
        f"temperature = {temperature}",
        f"input_price = {input_price}",
        f"cached_input_price = {cached_price}",
        f"output_price = {output_price}",
        f"thinking = {_toml_string(thinking)}",
        f"thinking_levels = {_toml_list(THINKING_LEVELS)}",
        # Without this Vibe silently has another vision model describe every
        # image for the active one; the runtime refuses a model the platform
        # does not list as vision-capable instead.
        f"supports_images = {'true' if info.vision else 'false'}",
    ]
    if info.context_length:
        lines.append(f"max_context_length = {info.context_length}")
    return "\n".join(lines) + "\n"


def render_agents_file(instructions: str) -> str:
    """The episode's ``$VIBE_HOME/AGENTS.md``.

    Vibe appends it to its own system prompt as user-level instructions
    ("These instructions OVERRIDE any default behavior"), so the TerminalWorld
    rules come after the vendor prompt rather than replacing it, as Codex
    takes them as developer instructions.
    """
    if not instructions.strip():
        raise ValueError("instructions must be non-empty")
    return instructions.strip() + "\n"


def model_host(base_url: str) -> str:
    return (urlparse(base_url).hostname or "").lower()

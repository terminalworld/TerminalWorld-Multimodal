"""The sealed Grok Build CLI (``grok``) configuration for one episode.

``grok agent stdio`` reads its models and switches from ``config.toml`` in
its home (``GROK_HOME``) and its agent profile from the file named by
``--agent-profile``. The runtime writes both once per episode, before the
first turn, so every turn runs the same sealed harness. Kept separate from
the runtime so the image build check renders exactly the files an episode
will use.

Tool containment, checked against the requests ``grok`` 1.0.70 actually
sends (captured offline against a fake endpoint, network off):

* the episode's agent profile declares an empty ``toolConfig``, which drops
  Grok Build's core toolset (shell, file, search, task, scheduler, subagent
  tools). Grok refuses a curated profile (``injectDefaultTools: false``)
  whose list is empty, so the profile keeps the session-level injection on;
* what injection would add back (the image and video tools, plan mode) is
  switched off in ``config.toml`` ``[features]`` and named again in the
  profile's ``disallowedTools``, together with every other built-in tool, so
  a release that injects one of them again still offers none.

The request then carries ``tools: []``. No MCP server, skill, plugin, hook,
workflow or memory is configured, the session is opened with
``mcpServers: []``, and the runtime refuses any tool call it sees.

The model is Grok 4.7 on Amazon Bedrock: Bedrock serves it only through its
cross-Region inference profiles (``global.xai.grok-4.7``, ``us.xai.grok-4.7``)
on the OpenAI-compatible ``bedrock-runtime`` endpoint, authenticated with a
Bedrock API key as a bearer token. Grok's built-in ``grok-4.7`` talks to the
xAI API instead, so the episode declares a custom model with that endpoint
and the model card's limits, and removes the built-in catalogue.
"""

from __future__ import annotations

import json
from dataclasses import dataclass


# The release the containment and the ACP contract were verified against,
# and the sha256 of its linux-x86_64 binary (https://x.ai/cli/grok-<v>-linux-x86_64).
GROK_BUILD_VERSION = "1.0.70"
GROK_BUILD_SHA256 = "22d281c5964c5444147328096ba2a221f3f0874c6858e27c825656a80f6e58e9"

BEDROCK_BASE_URL = "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"
DEFAULT_MODEL = "global.xai.grok-4.7"
# Both of Grok's OpenAI-shaped backends work against the same endpoint. The
# Responses API is the one Bedrock's model card and xAI document first, and
# the one on which Grok replays the model's encrypted reasoning
# (``include: ["reasoning.encrypted_content"]``, ``store: false``) on every
# later request; Chat Completions returns no reasoning to replay.
DEFAULT_API_BACKEND = "responses"
API_BACKENDS = ("responses", "chat_completions")

# Grok's inline-image budget is measured on the serialized request history:
# at the request-body cap less 3 MiB it drops the oldest images until half
# the cap remains (xai-chat-state image_budget.rs). Unset, the cap is the
# backend default of 50 MiB.
DEFAULT_MAX_REQUEST_BYTES = 50 * 2**20

# Agent profile file name under GROK_HOME.
AGENT_PROFILE = "tw-mm"

# Every built-in tool name Grok Build 1.0.70 offers in some configuration:
# the core toolset and the optional tools the default profile sent offline,
# plus the web, goal and LSP tools other features enable. ``Agent`` blocks
# subagent spawning.
BUILTIN_TOOLS: tuple[str, ...] = (
    "Agent",
    "run_terminal_command", "read_file", "write", "search_replace", "list_dir", "grep",
    "kill_command_or_subagent", "get_command_or_subagent_output", "wait_tasks",
    "todo_write", "spawn_subagent",
    "scheduler_create", "scheduler_delete", "scheduler_list", "monitor",
    "search_tool", "use_tool", "update_goal", "workflow",
    "enter_plan_mode", "exit_plan_mode", "ask_user_question", "send_feedback",
    "image_gen", "image_edit", "image_to_video", "reference_to_video",
    "web_search", "web_fetch", "lsp",
)

# Environment every grok process gets, besides GROK_HOME, HOME and the
# egress proxy. Each switches off, for the process, something config.toml
# also switches off: update checks, telemetry and trace upload, memory, the
# per-turn summary and title refresh requests (extra model calls), recaps,
# feedback, remote campaigns and prompt suggestions.
CLI_ENVIRONMENT = {
    "GROK_DISABLE_AUTOUPDATER": "1",
    "GROK_TELEMETRY_ENABLED": "0",
    "GROK_TELEMETRY_TRACE_UPLOAD": "0",
    "GROK_TELEMETRY_MIXPANEL_ENABLED": "0",
    "GROK_EXTERNAL_OTEL": "0",
    "GROK_MEMORY": "0",
    "GROK_TURN_SUMMARY": "0",
    "GROK_TITLE_REFRESH": "0",
    "GROK_SESSION_RECAP": "0",
    "GROK_FEEDBACK_ENABLED": "0",
    "GROK_CAMPAIGNS": "0",
    "GROK_PROMPT_SUGGESTIONS": "0",
    "DO_NOT_TRACK": "1",
}


@dataclass(frozen=True)
class ModelInfo:
    """One Bedrock model as the episode declares it to Grok."""

    model: str
    context_window: int
    image_in: bool
    efforts: tuple[str, ...]
    default_effort: str


def _bedrock_grok_4_7(model: str) -> ModelInfo:
    # Bedrock's model card (launched 2026-09-28): a 524,288-token window
    # shared by input and output, text and image input, reasoning efforts
    # low, medium, high (the default) and xhigh.
    return ModelInfo(
        model,
        524_288,
        image_in=True,
        efforts=("low", "medium", "high", "xhigh"),
        default_effort="high",
    )


# The global and US cross-Region inference profiles; Bedrock does not serve
# the bare model id (xai.grok-4.7) on demand.
BEDROCK_MODELS: dict[str, ModelInfo] = {
    model: _bedrock_grok_4_7(model) for model in ("global.xai.grok-4.7", "us.xai.grok-4.7")
}

# USD per 1M tokens (input, cache read, output), Standard tier, from Bedrock's
# model card read 2026-10-25: Global cross-Region inference, and the US
# geographic profile at +10%. Bedrock caches implicitly and bills no cache
# writes. Grok reports no cost for a custom endpoint, so the runtime prices
# each turn's tokens with these rates.
BEDROCK_PRICES: dict[str, tuple[float, float, float]] = {
    "global.xai.grok-4.7": (2.00, 0.50, 6.00),
    "us.xai.grok-4.7": (2.20, 0.55, 6.60),
}
BEDROCK_PRICES_DATE = "2026-10-25"


def turn_cost_usd(model: str, usage: dict[str, int] | None) -> float | None:
    """The list-price cost of one turn's tokens (ACP usage: ``inputTokens``
    is the whole prompt, ``cachedReadTokens`` its cached part, and
    ``outputTokens`` includes reasoning)."""
    rates = BEDROCK_PRICES.get(model)
    if rates is None or not usage:
        return None
    cached = usage.get("cachedReadTokens", 0)
    uncached = max(usage.get("inputTokens", 0) - cached, 0)
    input_rate, cached_rate, output_rate = rates
    return (uncached * input_rate + cached * cached_rate + usage.get("outputTokens", 0) * output_rate) / 1e6


# The catalogue Grok ships without a remote fetch. Removed so no session can
# fall back to a model that is not on the episode's endpoint.
BUILTIN_MODELS: tuple[str, ...] = ("grok-4.7", "grok-4.6", "grok-4.5")


def model_alias(model: str) -> str:
    """The catalogue key the episode's model is declared under."""
    return f"bedrock-{model}"


def _toml_string(value: str) -> str:
    # A JSON string is a valid TOML basic string.
    return json.dumps(value)


def _toml_list(values: list[str] | tuple[str, ...]) -> str:
    return "[" + ", ".join(_toml_string(v) for v in values) + "]"


def render_config(
    *,
    api_key: str,
    info: ModelInfo,
    base_url: str = BEDROCK_BASE_URL,
    effort: str | None = None,
    api_backend: str = DEFAULT_API_BACKEND,
    max_request_bytes: int | None = None,
) -> str:
    """The episode's ``config.toml``.

    The model is a custom ``[model.<alias>]`` entry on the Bedrock endpoint
    with the key inline (it reaches grok only through this file), the model
    card's context window and its reasoning efforts; without a declared
    effort menu Grok sends no effort at all. Session titles use the same
    model, since the default title model is not on this endpoint.
    """
    if not api_key:
        raise ValueError("api_key must be non-empty")
    if api_backend not in API_BACKENDS:
        raise ValueError(f"api_backend must be one of {list(API_BACKENDS)}, got {api_backend!r}")
    chosen = effort or info.default_effort
    if chosen not in info.efforts:
        raise ValueError(f"effort {chosen!r} is not one of {list(info.efforts)} for {info.model!r}")
    if max_request_bytes is not None and max_request_bytes <= 0:
        raise ValueError("max_request_bytes must be positive")
    alias = model_alias(info.model)
    key = _toml_string(alias)
    lines = [
        "[cli]",
        "auto_update = false",
        "",
        # Benchmark episodes are not telemetry. Everything below that would
        # make a model request of its own (turn summaries, title refresh,
        # recaps) or offer a tool (image/video generation, web fetch, LSP,
        # questions to the user, file writes) is off.
        "[features]",
        "telemetry = false",
        "remote_fetch = false",
        "managed_config = false",
        "campaigns = false",
        "feedback = false",
        "turn_summary = false",
        "title_refresh = false",
        "session_recap = false",
        "session_search = false",
        "codebase_indexing = false",
        "image_gen = false",
        "video_gen = false",
        "web_fetch = false",
        "backend_tools = false",
        "ask_user_question = false",
        "auto_wake = false",
        "write_file = false",
        "voice_mode = false",
        "lsp_tools = false",
        "non_git_warning = false",
        "",
        "[memory]",
        "enabled = false",
        "",
        "[workflows]",
        "enabled = false",
        "",
        "[ui]",
        "prompt_suggestions = false",
        "",
        "[models]",
        f"default = {key}",
        f"session_summary = {key}",
        f"default_reasoning_effort = {_toml_string(chosen)}",
        f"allowed_models = {_toml_list([alias])}",
        f"disabled_models = {_toml_list(BUILTIN_MODELS)}",
        "",
        f"[model.{key}]",
        f"model = {_toml_string(info.model)}",
        f"name = {_toml_string(info.model)}",
        f"base_url = {_toml_string(base_url)}",
        f"api_backend = {_toml_string(api_backend)}",
        # Bedrock's OpenAI gateways reject reasoning.summary; "none" omits it.
        'reasoning_summary = "none"',
        f"api_key = {_toml_string(api_key)}",
        f"context_window = {info.context_window}",
    ]
    if max_request_bytes is not None:
        lines.append(f"max_request_bytes = {max_request_bytes}")
    for level in info.efforts:
        lines += [
            "",
            f"[[model.{key}.reasoning_efforts]]",
            f"id = {_toml_string(level)}",
            f"value = {_toml_string(level)}",
        ]
        if level == info.default_effort:
            lines.append("default = true")
    return "\n".join(lines) + "\n"


def render_agent_profile(instructions: str) -> str:
    """The episode's agent profile (``--agent-profile``).

    The body extends Grok Build's own system prompt (``promptMode`` defaults
    to ``extend``), so the TerminalWorld rules are appended after it rather
    than replacing it, as Codex takes them as developer instructions. The
    empty ``toolConfig`` and the denylist are the containment; project
    files, skills and AGENTS.md discovery are off.
    """
    if not instructions.strip():
        raise ValueError("instructions must be non-empty")
    frontmatter = [
        "---",
        f"name: {AGENT_PROFILE}",
        "description: TerminalWorld-MM decision agent",
        "toolConfig:",
        "  tools: []",
        "injectDefaultTools: true",
        f"disallowedTools: [{', '.join(BUILTIN_TOOLS)}]",
        "discoverSkills: false",
        "inheritSkills: false",
        "agentsMd: false",
        "---",
    ]
    return "\n".join(frontmatter) + "\n" + instructions.strip() + "\n"

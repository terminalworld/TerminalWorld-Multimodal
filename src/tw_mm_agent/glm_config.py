"""The sealed ZCode (``zcode``) configuration for one episode.

ZCode is Z.ai's own agent harness for GLM models. Its headless CLI reads the
provider, key and model selection from a personal provider config file
(``ZCODE_PERSONAL_PROVIDER_CONFIG_FILE``), its model catalogue from the
built-in provider config shipped with it (``ZCODE_BUILTIN_PROVIDER_CONFIG_FILE``;
naming both also stops the hourly catalogue refresh from zcode.z.ai), and its
feature switches from ``$HOME/.zcode/cli/config.json``. The runtime writes
these once per episode, before the first turn.

Tool containment, checked against the request ``zcode -p`` actually sends
(captured offline for ZCode at commit :data:`ZCODE_COMMIT`, CLI 0.16.9):

* ``--disallowed-tools`` with every built-in tool name
  (:data:`BUILTIN_TOOLS`) removes them from the registry, and the request
  then carries no ``tools`` field at all;
* ``config.json`` switches off MCP servers, plugins (and with them the
  browser-use plugin), subagents, skills, hooks and memory, so nothing adds a
  tool back; it also removes the Memory section from the system prompt;
* ``--mode build`` makes any tool call that still appeared need an approval,
  which headless ZCode denies. It does not change the request.

Each turn's event stream reports how many tools the model was offered
(``session.updated`` ``toolCount``); the runtime refuses anything but 0.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse


# The source the agent image builds, and the CLI version it reports.
ZCODE_COMMIT = "29628c9acdb81b703bbd4080c207a0e7ce5e276e"
ZCODE_CLI_VERSION = "0.16.9"

DEFAULT_MODEL = "GLM-5.3-Flash"
# Z.ai's pay-as-you-go API (template ``zai-standard-api``); mainland-China
# keys use BigModel's (``bigmodel-standard-api``). The Anthropic-style
# endpoints are not used: ZCode reroutes them to its Coding Plan gateway.
DEFAULT_BASE_URL = "https://api.z.ai/api/paas/v4"
CHINA_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"

# Where the model requests go. ``zai``: Z.ai's (or BigModel's) own API, the
# key in ZAI_API_KEY. ``mistral``: Mistral's La Plateforme, which serves GLM
# under its own model ids and bills the Mistral key (MISTRAL_API_KEY); ZCode
# still runs its own model (catalogue entry, reasoning levels, media budget)
# and reaches Mistral through the loopback relay in
# :mod:`tw_mm_agent.glm_mistral`, which renames the model on the wire.
ZAI_ENDPOINT = "zai"
MISTRAL_ENDPOINT = "mistral"
ENDPOINTS = (ZAI_ENDPOINT, MISTRAL_ENDPOINT)
MISTRAL_BASE_URL = "https://api.mistral.ai/v1"
# Mistral's id (the run's model name and the wire model) -> the ZCode model it
# is. Mistral lists zai-glm-5-3-flash with vision (2026-11-02); its other
# zai-glm-* ids are text-only.
MISTRAL_MODELS: dict[str, str] = {"zai-glm-5-3-flash": "GLM-5.3-Flash"}
DEFAULT_MISTRAL_MODEL = "zai-glm-5-3-flash"


def endpoint_for_model(model: str | None) -> str:
    """The endpoint a model id implies: Mistral's ids are served only there."""
    return MISTRAL_ENDPOINT if model in MISTRAL_MODELS else ZAI_ENDPOINT


def zcode_model_for(endpoint: str, model: str) -> str:
    """The ZCode model that runs for the requested ``model`` on ``endpoint``."""
    if endpoint == MISTRAL_ENDPOINT:
        try:
            return MISTRAL_MODELS[model]
        except KeyError:
            raise ValueError(
                f"model {model!r} is not one Mistral serves for ZCode; known: {sorted(MISTRAL_MODELS)}"
            ) from None
    return model

# Every tool ZCode 0.16.9 registers (core/src/tool/handlers/index.ts and the
# contracts' tool names). MCP tools (mcp__*) are removed by config.json.
BUILTIN_TOOLS: tuple[str, ...] = (
    "Read", "Write", "Edit", "Bash", "Glob", "Grep", "WebFetch", "WebSearch",
    "TodoRead", "TodoWrite", "CronCreate", "CronList", "CronUpdate", "CronDelete",
    "OffPeakCreate", "OffPeakList", "EnterPlanMode", "ExitPlanMode",
    "AskUserQuestion", "SendMessage", "RespondToCoordinator", "submit_result",
    "escalate", "TaskOutput", "TaskStop", "ReadSessionContext", "Agent", "Task",
    "Skill", "js", "CreateWorkflow", "AmendWorkflow", "SaveWorkflow",
    "EvalWorkflowSnippet", "ListWorkflowRuns", "GetWorkflowRun",
    "ResumeWorkflowRun", "ResolveWorkflowQuestion", "ListSavedWorkflows",
    "ListModels",
)

# $HOME/.zcode/cli/config.json
CLI_CONFIG: dict[str, Any] = {
    "features": {"mcp": False, "subagent": False, "skill": False, "memory": False},
    "skills": {"enabled": False},
    "plugins": {"enabled": False},
    "hooks": {"enabled": False},
    "memory": {"use": False},
}

# Environment zcode needs on every turn, besides HOME and the config paths.
CLI_ENVIRONMENT = {
    # Model-request telemetry off; OTLP export only exists when OTEL_* is set.
    "ZCODE_MODEL_TELEMETRY_ENABLED": "0",
    # ZCode's product service (account, Coding Plan gateway, catalogue
    # refresh). An API-key episode needs none of it; a closed port makes any
    # attempt fail fast instead of leaving the container.
    "ZCODE_BASE_URL": "http://127.0.0.1:9",
    "DO_NOT_TRACK": "1",
}


def template_id(base_url: str) -> str:
    """ZCode's provider template for this API-key endpoint."""
    host = (urlparse(base_url).hostname or "").lower()
    return "bigmodel-standard-api" if host.endswith("bigmodel.cn") else "zai-standard-api"


def _template_base_url(template: str) -> str:
    return CHINA_BASE_URL if template == "bigmodel-standard-api" else DEFAULT_BASE_URL


@dataclass(frozen=True)
class ModelProfile:
    """What ZCode's built-in catalogue says about one model on one template."""

    model: str
    enabled: bool
    listed: bool
    supports_image: bool
    reasoning_levels: tuple[str, ...]
    context_window: int | None


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def model_profile(builtin: dict[str, Any], template: str, model: str, base_url: str) -> ModelProfile:
    """Resolve a model the way ZCode's rule layers do, for the facts we need.

    Generic model rules (regex on the id, case-insensitive), then the
    template's own rules (``enabled``), then rules tied to the endpoint.
    The episode still checks the model ZCode actually selected on every turn,
    because ZCode silently falls back to another model when the configured
    one is not selectable.
    """
    config = builtin.get("config", builtin)
    rules = config.get("modelConfigRules", {})
    merged: dict[str, Any] = {}
    for rule in rules.get("modelRules", []):
        if re.fullmatch(rule.get("modelMatch", ""), model, re.IGNORECASE):
            merged = _merge(merged, rule.get("config", {}))
    for rule in rules.get("templateModelRules", []):
        if rule.get("templateId") == template and rule.get("modelId") == model:
            merged = _merge(merged, rule.get("config", {}))
    for rule in rules.get("providerSiteRules", []):
        url_match = rule.get("baseUrlMatch")
        if url_match and re.fullmatch(url_match, base_url) and re.fullmatch(
            rule.get("modelMatch", ".*"), model, re.IGNORECASE
        ):
            merged = _merge(merged, rule.get("config", {}))
    listed = False
    for template_rule in config.get("providerConfigRules", {}).get("templateRules", []):
        if template_rule.get("templateId") == template:
            listed = model in (template_rule.get("config", {}).get("builtinModelIds") or [])
    properties = merged.get("properties", {})
    levels = merged.get("optionSpecs", {}).get("reasoningLevel", {}).get("values") or []
    window = properties.get("contextWindow")
    return ModelProfile(
        model=model,
        enabled=bool(merged.get("enabled", True)),
        listed=listed,
        supports_image=bool(properties.get("inputFormat", {}).get("supportsImage", False)),
        reasoning_levels=tuple(str(level) for level in levels),
        context_window=int(window) if isinstance(window, (int, float)) else None,
    )


def default_reasoning_level(profile: ModelProfile) -> str | None:
    """The level ZCode itself picks when a user selects the model.

    ``completeNewModelSelection`` takes the last (highest) declared level.
    """
    return profile.reasoning_levels[-1] if profile.reasoning_levels else None


def render_provider_config(
    *,
    api_key: str,
    model: str,
    base_url: str | None = None,
    reasoning_level: str | None = None,
) -> str:
    """The episode's personal provider config.

    One API-key provider from ZCode's own Z.ai (or BigModel) API template, the
    shape ZCode's legacy-config importer writes, and that provider's model as
    the default selection.
    """
    if not api_key:
        raise ValueError("api_key must be non-empty")
    if not model:
        raise ValueError("model must be non-empty")
    url = base_url or DEFAULT_BASE_URL
    template = template_id(url)
    provider_config: dict[str, Any] = {
        "group": "standard-personal",
        "access": {"type": "api-key", "apiKey": api_key},
    }
    if url.rstrip("/") != _template_base_url(template):
        provider_config["api"] = {"type": "openai-chat-completions", "baseUrl": url}
    selection: dict[str, Any] = {"providerId": template, "modelId": model}
    if reasoning_level:
        selection["options"] = {"reasoningLevel": reasoning_level}
    payload = {
        "schemaVersion": 1,
        "config": {
            "providerConfigRules": {
                "providerRules": [
                    {"providerId": template, "templateId": template, "config": provider_config}
                ]
            },
            "modelConfigRules": {"providerModelRules": [], "manualProviderModelRules": []},
            "defaultModelSelection": selection,
        },
    }
    return json.dumps(payload, indent=2) + "\n"


def render_cli_config() -> str:
    return json.dumps(CLI_CONFIG, indent=2) + "\n"

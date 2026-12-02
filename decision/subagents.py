"""AstrBot v4.30+ reusable SubAgent configuration discovery and prompt filtering."""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

_SUBAGENT_BLOCK_RE = re.compile(
    r"(?ms)<subagent_instructions>\s*.*?<agent_configs>\s*(?P<configs>.*?)\s*</agent_configs>\s*</subagent_instructions>"
)
_AGENT_CONFIGS_RE = re.compile(
    r"(?ms)(<agent_configs>\s*)(?P<configs>.*?)(\s*</agent_configs>)"
)


@dataclass(slots=True)
class SubAgentSpec:
    """Normalized SubAgent entry extracted from AstrBot v4.30+ runtime or prompt."""

    name: str
    display_name: str = ""
    description: str = ""
    runtime: str = ""
    active: bool = True
    is_subagent: bool = True


def _build_description(name: str, description: str, runtime: str) -> str:
    parts = [part.strip() for part in (name, description) if str(part or "").strip()]
    base = " — ".join(parts) if len(parts) > 1 else (parts[0] if parts else "")
    if runtime:
        return f"{base} [{runtime}]" if base else f"[{runtime}]"
    return base


def extract_subagents_from_prompt(system_prompt: str) -> list[SubAgentSpec]:
    """Parse AstrBot's `<subagent_instructions><agent_configs>...</agent_configs>` JSON."""

    text = str(system_prompt or "")
    match = _SUBAGENT_BLOCK_RE.search(text)
    if not match:
        return []
    raw_json = html.unescape(match.group("configs")).strip()
    if not raw_json:
        return []
    try:
        parsed = json.loads(raw_json)
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(parsed, list):
        return []
    result: list[SubAgentSpec] = []
    seen: set[str] = set()
    for item in parsed:
        if not isinstance(item, dict):
            continue
        config_id = str(item.get("config_id", "") or "").strip()
        if not config_id or config_id in seen:
            continue
        seen.add(config_id)
        display_name = str(item.get("name", "") or "").strip()
        description = str(item.get("description", "") or "").strip()
        runtime = str(item.get("runtime", "") or "").strip()
        result.append(
            SubAgentSpec(
                name=config_id,
                display_name=display_name or config_id,
                description=_build_description(display_name, description, runtime),
                runtime=runtime,
                active=True,
            )
        )
    return result


def filter_subagents_prompt(system_prompt: str, allowed_ids: Iterable[str]) -> str:
    """Filter `<agent_configs>` in AstrBot's `<subagent_instructions>` block."""

    text = str(system_prompt or "")
    match = _SUBAGENT_BLOCK_RE.search(text)
    if not match:
        return text
    allowed = {str(item).strip() for item in allowed_ids if str(item).strip()}
    raw_json = html.unescape(match.group("configs")).strip()
    try:
        parsed = json.loads(raw_json) if raw_json else []
    except (TypeError, ValueError, json.JSONDecodeError):
        return text
    if not isinstance(parsed, list):
        return text
    kept = [
        item
        for item in parsed
        if isinstance(item, dict) and str(item.get("config_id", "") or "").strip() in allowed
    ]
    if not kept:
        return text[: match.start()] + text[match.end() :]
    replacement_json = html.escape(json.dumps(kept, ensure_ascii=False), quote=False)

    def replace_block(inner_match: re.Match[str]) -> str:
        return f"{inner_match.group(1)}{replacement_json}{inner_match.group(3)}"

    updated_block = _AGENT_CONFIGS_RE.sub(replace_block, match.group(0), count=1)
    return text[: match.start()] + updated_block + text[match.end() :]


async def list_configured_subagents(context: Any) -> list[SubAgentSpec]:
    """Read reusable SubAgent specifications from AstrBot v4.30+ AgentRuntime."""

    agent_service = getattr(context, "agent", None)
    runtimes = getattr(agent_service, "_runtimes", None)
    if not isinstance(runtimes, dict):
        return []
    astrbot_runtime = runtimes.get("astrbot")
    agent_configs = getattr(astrbot_runtime, "agent_configs", None)
    list_fn = getattr(agent_configs, "list", None)
    if not callable(list_fn):
        return []
    try:
        configs = await list_fn()
    except Exception:
        return []
    specs: list[SubAgentSpec] = []
    seen: set[str] = set()
    for cfg in configs or ():
        config_id = str(getattr(cfg, "config_id", "") or "").strip()
        if not config_id or config_id in seen:
            continue
        seen.add(config_id)
        display_name = str(getattr(cfg, "name", "") or "").strip()
        description = str(getattr(cfg, "description", "") or "").strip()
        runtime = str(getattr(cfg, "runtime", "") or "").strip()
        specs.append(
            SubAgentSpec(
                name=config_id,
                display_name=display_name or config_id,
                description=_build_description(display_name, description, runtime),
                runtime=runtime,
                active=bool(getattr(cfg, "enabled", True)),
            )
        )
    return specs


def merge_subagent_candidates(*groups: Sequence[Any]) -> list[Any]:
    """Merge SubAgent objects (SubAgentSpec / HandoffTool) preserving first occurrence."""

    merged: list[Any] = []
    seen: set[str] = set()
    for group in groups:
        for item in group or ():
            name = str(getattr(item, "name", "") or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            merged.append(item)
    return merged

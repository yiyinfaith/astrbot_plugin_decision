from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from .context import is_handoff_tool, is_mcp_tool, tool_is_active

DECISION_TOOL_NAME = "decision_judge"
DEFAULT_MAIN_LLM_POST_PROMPT = """<decision_routing_hint>
当前场景需要根据用户请求选择合适的能力。
推荐你优先考虑使用以下 Tool：{tools}
如果确有必要调用 MCP 能力，推荐你考虑以下 MCP：{mcps}
如果确有必要使用 Skill，推荐你考虑以下 Skill：{skills}
如果确有必要委派，推荐你考虑以下 SubAgent：{subagents}

以上是 Decision Engine 根据当前场景给出的推荐；你仍需自行判断是否调用、调用哪些参数，以及是否委派。
推荐列表可以为空，也可以同时包含多个候选。
</decision_routing_hint>"""
ROUTING_HINT_TEMPLATE = DEFAULT_MAIN_LLM_POST_PROMPT
ROUTING_HINT_MARKER = "<astrbot_plugin_decision_routing>"
ROUTING_HINT_END_MARKER = "</astrbot_plugin_decision_routing>"


@dataclass(slots=True)
class RoutingOutcome:
    selected: list[Any]
    handoffs: list[Any]
    decision_tool: Any | None
    recommended_tools: list[str] = field(default_factory=list)
    recommended_mcp: list[str] = field(default_factory=list)
    recommended_subagents: list[str] = field(default_factory=list)
    # Appended after the historical fields to preserve positional construction
    # compatibility for integrations that used RoutingOutcome directly.
    selected_skills: list[Any] = field(default_factory=list)
    recommended_skills: list[str] = field(default_factory=list)
    selected_subagents: list[Any] = field(default_factory=list)


def choose_tools(
    original_tools: Sequence[Any],
    noul_answers: Mapping[str, Mapping[str, Any]],
    question_to_tool: Mapping[str, str],
    *,
    threshold: float,
    always_keep: set[str],
    decision_tool: Any | None,
    always_keep_recommend: set[str] | None = None,
    always_keep_handoffs: set[str] | None = None,
    always_keep_handoffs_recommend: set[str] | None = None,
    question_to_handoff: Mapping[str, str] | None = None,
    filter_ordinary: bool = True,
    always_keep_mcp: set[str] | None = None,
    always_keep_mcp_recommend: set[str] | None = None,
    question_to_mcp: Mapping[str, str] | None = None,
    filter_mcp: bool = True,
    skills: Sequence[Any] | None = None,
    always_keep_skills: set[str] | None = None,
    always_keep_skills_recommend: set[str] | None = None,
    question_to_skill: Mapping[str, str] | None = None,
    filter_skills: bool = True,
    filter_handoffs: bool = False,
    subagents: Sequence[Any] | None = None,
) -> RoutingOutcome:
    """Route Tools, MCP tools, Skills and handoffs using independent switches.

    Decision answers are always used to build recommendations. ``filter_ordinary``
    ``filter_mcp`` and ``filter_handoffs`` only control what remains visible to
    the main LLM.
    ``always_keep_recommend`` is intentionally separate from ``always_keep``:
    a manually preserved tool may be retained without being recommended.
    """

    final: list[Any] = []
    selected_skills: list[Any] = []
    selected_subagents: list[Any] = []
    handoffs: list[Any] = []
    recommended_tools: list[str] = []
    recommended_mcp: list[str] = []
    recommended_skills: list[str] = []
    recommended_subagents: list[str] = []
    always_keep_recommend = always_keep_recommend or set()
    always_keep_handoffs = always_keep_handoffs or set()
    always_keep_handoffs_recommend = always_keep_handoffs_recommend or set()
    always_keep_mcp = always_keep_mcp or set()
    always_keep_mcp_recommend = always_keep_mcp_recommend or set()
    always_keep_skills = always_keep_skills or set()
    always_keep_skills_recommend = always_keep_skills_recommend or set()
    # Invert each question map once, so every candidate looks up its own
    # question ids directly instead of scanning the whole map.
    def questions_by_name(mapping: Mapping[str, str] | None) -> dict[str, list[str]]:
        inverted: dict[str, list[str]] = {}
        for qid, candidate in (mapping or {}).items():
            inverted.setdefault(candidate, []).append(qid)
        return inverted

    def selected(question_ids: Sequence[str]) -> bool:
        for qid in question_ids:
            score = noul_answers.get(qid, {}).get("noul")
            if isinstance(score, (int, float)) and not isinstance(score, bool) and score >= threshold:
                return True
        return False

    tool_questions = questions_by_name(question_to_tool)
    mcp_questions = questions_by_name(question_to_mcp)
    skill_questions = questions_by_name(question_to_skill)
    handoff_questions = questions_by_name(question_to_handoff)
    seen: set[str] = set()
    for tool in original_tools:
        name = str(getattr(tool, "name", ""))
        if not name or name in seen:
            continue
        seen.add(name)
        # An inactive registration is not callable in the current request.
        # Keep it visible in the WebUI for diagnosis, but never re-add it via
        # Always Keep or the fail-open routing path.
        if not tool_is_active(tool):
            continue
        if name == DECISION_TOOL_NAME or tool is decision_tool:
            # When ordinary Tool filtering is disabled, the category is
            # explicitly pass-through.  Keep ``decision_judge`` with the rest of
            # the full tool set even if the manual Always Keep checkbox is
            # off; filtering it would violate the unfiltered category rule.
            if name in always_keep or not filter_ordinary:
                final.append(tool)
            if name in always_keep_recommend and name in always_keep:
                recommended_tools.append(name)
            continue
        if is_handoff_tool(tool):
            handoffs.append(tool)
            keep = name in always_keep_handoffs
            selected_by_decision = selected(handoff_questions.get(name, ()))
            if not keep and filter_handoffs:
                keep = selected_by_decision
            elif not keep:
                keep = True
            if keep:
                final.append(tool)
                selected_subagents.append(tool)
            if selected_by_decision or (
                name in always_keep_handoffs and name in always_keep_handoffs_recommend
            ):
                if name not in recommended_subagents:
                    recommended_subagents.append(name)
            continue
        if is_mcp_tool(tool):
            keep = name in always_keep_mcp
            selected_by_decision = selected(mcp_questions.get(name, ()))
            if not keep and filter_mcp:
                keep = selected_by_decision
            elif not keep:
                keep = True
            if keep:
                final.append(tool)
            if selected_by_decision or (name in always_keep_mcp and name in always_keep_mcp_recommend):
                recommended_mcp.append(name)
            continue
        keep = name in always_keep
        selected_by_decision = selected(tool_questions.get(name, ()))
        if not keep and filter_ordinary:
            keep = selected_by_decision
        elif not keep:
            keep = True
        if keep:
            final.append(tool)
        # Decision-selected candidates are always recommendations, including a
        # tool that is also manually kept.  The manual recommendation switch
        # only controls a kept tool that the decision model did not select.
        if selected_by_decision or (name in always_keep and name in always_keep_recommend):
            if name not in recommended_tools:
                recommended_tools.append(name)

    for skill in skills or ():
        name = str(getattr(skill, "name", ""))
        if not name or not tool_is_active(skill):
            continue
        keep = name in always_keep_skills
        selected_by_decision = selected(skill_questions.get(name, ()))
        if not keep and filter_skills:
            keep = selected_by_decision
        elif not keep:
            keep = True
        if keep:
            selected_skills.append(skill)
        if selected_by_decision or (name in always_keep_skills and name in always_keep_skills_recommend):
            recommended_skills.append(name)

    seen_subagents = {str(getattr(item, "name", "")) for item in handoffs}
    for agent in subagents or ():
        name = str(getattr(agent, "name", ""))
        if not name or name in seen_subagents or not tool_is_active(agent):
            continue
        seen_subagents.add(name)
        handoffs.append(agent)
        keep = name in always_keep_handoffs
        selected_by_decision = selected(handoff_questions.get(name, ()))
        if not keep and filter_handoffs:
            keep = selected_by_decision
        elif not keep:
            keep = True
        if keep:
            selected_subagents.append(agent)
        if selected_by_decision or (
            name in always_keep_handoffs and name in always_keep_handoffs_recommend
        ):
            if name not in recommended_subagents:
                recommended_subagents.append(name)

    if (
        decision_tool is not None
        and DECISION_TOOL_NAME in always_keep
        and all(getattr(tool, "name", None) != DECISION_TOOL_NAME for tool in final)
    ):
        final.append(decision_tool)
        if (
            DECISION_TOOL_NAME in always_keep_recommend
            and DECISION_TOOL_NAME not in recommended_tools
        ):
            recommended_tools.append(DECISION_TOOL_NAME)
    return RoutingOutcome(
        selected=final,
        handoffs=handoffs,
        decision_tool=decision_tool,
        selected_skills=selected_skills,
        recommended_tools=recommended_tools,
        recommended_mcp=recommended_mcp,
        recommended_skills=recommended_skills,
        recommended_subagents=recommended_subagents,
        selected_subagents=selected_subagents,
    )


def recommendations_from_noul(
    noul_answers: Mapping[str, Mapping[str, Any]],
    question_to_name: Mapping[str, str],
    *,
    threshold: float,
) -> list[str]:
    """Return every candidate whose individual Noul answer passes ``threshold``.

    The function deliberately does not choose a single winner. It can return
    zero, one, or many names while preserving the order of the question map.
    """

    recommendations: list[str] = []
    seen: set[str] = set()
    for question_id, name in question_to_name.items():
        if not name or name in seen:
            continue
        answer = noul_answers.get(question_id, {})
        value = answer.get("noul") if isinstance(answer, Mapping) else None
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= threshold:
            recommendations.append(name)
            seen.add(name)
    return recommendations


def render_routing_prompt(
    template: str,
    *,
    recommended_tools: Sequence[str] = (),
    recommended_mcp: Sequence[str] = (),
    recommended_skills: Sequence[str] = (),
    recommended_subagents: Sequence[str] = (),
) -> str:
    """Render the configurable post-decision prompt without interpreting other braces."""

    tools_text = ", ".join(dict.fromkeys(str(name) for name in recommended_tools if name))
    mcp_text = ", ".join(dict.fromkeys(str(name) for name in recommended_mcp if name))
    skills_text = ", ".join(dict.fromkeys(str(name) for name in recommended_skills if name))
    subagents_text = ", ".join(dict.fromkeys(str(name) for name in recommended_subagents if name))
    # Deliberately use targeted replacement rather than str.format: users may
    # put their own JSON/schema braces in the editable prompt.
    return (
        str(template)
        .replace("{tools}", tools_text or "(无)")
        .replace("{mcps}", mcp_text or "(无)")
        .replace("{skills}", skills_text or "(无)")
        .replace("{subagents}", subagents_text or "(无)")
    )


def append_system_prompt(req: Any, text: str) -> None:
    """Append one plugin-owned system section while preserving all existing text."""

    text = str(text or "").strip()
    if not text:
        return
    current = str(getattr(req, "system_prompt", "") or "")
    # A request should normally pass this hook once, but this guard keeps a
    # retry or nested invocation from duplicating the same routing section.
    if ROUTING_HINT_MARKER in current:
        return
    section = f"{ROUTING_HINT_MARKER}\n{text}\n{ROUTING_HINT_END_MARKER}"
    req.system_prompt = f"{current}\n\n{section}" if current else section


def add_routing_hint(
    req: Any,
    recommendation: str | None = None,
    *,
    template: str = DEFAULT_MAIN_LLM_POST_PROMPT,
    recommended_tools: Sequence[str] = (),
    recommended_mcp: Sequence[str] = (),
    recommended_skills: Sequence[str] = (),
    recommended_subagents: Sequence[str] = (),
) -> None:
    """Append an advisory hint to the main LLM system prompt.

    ``recommendation`` remains accepted for compatibility with older callers;
    it is treated as a single SubAgent recommendation.
    """

    if recommendation and not recommended_subagents:
        recommended_subagents = (recommendation,)
    text = render_routing_prompt(
        template,
        recommended_tools=recommended_tools,
        recommended_mcp=recommended_mcp,
        recommended_skills=recommended_skills,
        recommended_subagents=recommended_subagents,
    )
    append_system_prompt(req, text)


def decision_tool_parameters() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "state": {
                "type": "string",
                "description": "The smallest relevant state for the decision.",
            },
            "decision_type": {
                "type": "string",
                "enum": ["noul", "choice", "score"],
                "description": "The structured decision primitive to use.",
            },
            "instructions": {
                "type": "string",
                "description": "The yes/no question, choice question, or score rubric question.",
            },
            "choice_options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "key": {"type": "string"},
                        "description": {"type": "string"},
                    },
                    "required": ["key", "description"],
                },
                "description": "Choice keys and what each key means.",
            },
            "score_levels": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Ordered score levels from lowest to highest.",
            },
        },
        "required": ["state", "decision_type", "instructions"],
    }


def compact_answer(answer: Mapping[str, Any]) -> str:
    return json.dumps(dict(answer), ensure_ascii=False, separators=(",", ":"))

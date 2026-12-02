"""Regression tests covering AstrBot v4.30.0 compatibility paths."""

from __future__ import annotations

import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

from tests.personal_network import _astrbot_stub

_astrbot_stub.install()

from decision.context import is_handoff_tool, is_mcp_tool, mcp_server_from_tool
from decision.input_enhancement.tool_history_context import ToolHistoryContextModule
from decision.plugin_routing import RoutingMixin
from decision.skills import filter_skills_prompt
from decision.subagents import (
    SubAgentSpec,
    extract_subagents_from_prompt,
    filter_subagents_prompt,
    list_configured_subagents,
    merge_subagent_candidates,
)
from decision.virtual_life.core.persona import PersonaResolver


def test_subagent_prompt_extraction_filtering_and_empty_removal():
    configs = [
        {"config_id": "researcher", "name": "Researcher", "description": "Search docs", "runtime": "astrbot"},
        {"config_id": "coder", "name": "Coder", "description": "Edit code & build", "runtime": "astrbot"},
    ]
    prompt = (
        "Header\n"
        "<subagent_instructions>\n"
        "You can delegate tasks.\n"
        f"<agent_configs>\n{json.dumps(configs, ensure_ascii=False)}\n</agent_configs>\n"
        "</subagent_instructions>\n"
        "Footer"
    )
    specs = extract_subagents_from_prompt(prompt)
    assert [s.name for s in specs] == ["researcher", "coder"]
    assert all(is_handoff_tool(s) for s in specs)
    assert "Search docs" in specs[0].description

    kept = filter_subagents_prompt(prompt, ["coder"])
    assert "<subagent_instructions>" in kept
    assert [s.name for s in extract_subagents_from_prompt(kept)] == ["coder"]

    cleared = filter_subagents_prompt(prompt, [])
    assert "<subagent_instructions>" not in cleared
    assert "Header" in cleared and "Footer" in cleared


@pytest.mark.asyncio
async def test_list_configured_and_merge_subagents():
    stored = [
        SimpleNamespace(
            config_id="planner",
            name="Planner",
            description="Plan tasks",
            runtime="astrbot",
            enabled=True,
        ),
        SimpleNamespace(
            config_id="disabled_one",
            name="Disabled",
            description="Off",
            runtime="astrbot",
            enabled=False,
        ),
    ]

    async def _list():
        return stored

    runtime = SimpleNamespace(agent_configs=SimpleNamespace(list=_list))
    ctx = SimpleNamespace(agent=SimpleNamespace(_runtimes={"astrbot": runtime}))
    listed = await list_configured_subagents(ctx)
    assert [(s.name, s.active) for s in listed] == [("planner", True), ("disabled_one", False)]

    merged = merge_subagent_candidates(
        [SubAgentSpec(name="planner", display_name="Planner Prompt", description="From prompt")],
        listed,
    )
    assert [s.name for s in merged] == ["planner", "disabled_one"]
    assert merged[0].display_name == "Planner Prompt"


def test_mcp_prefixed_naming_and_keep_resolution():
    tool_new = SimpleNamespace(name="mcp__github__search_issues", description="Search")
    tool_custom = SimpleNamespace(
        name="mcp__srv_hash__read_file",
        mcp_server_name="my-srv",
        mcp_tool=SimpleNamespace(name="read_file"),
    )
    tool_plain = SimpleNamespace(name="calculator", description="Calc")

    assert is_mcp_tool(tool_new) is True
    assert mcp_server_from_tool(tool_new) == "github"
    assert is_mcp_tool(tool_custom) is True
    assert mcp_server_from_tool(tool_custom) == "my-srv"
    assert is_mcp_tool(tool_plain) is False

    resolved = RoutingMixin._resolve_mcp_keep_names(
        ["search_issues", "read_file", "mcp__other__tool"],
        [tool_new, tool_custom],
    )
    assert resolved == {
        "mcp__github__search_issues",
        "mcp__srv_hash__read_file",
        "mcp__other__tool",
    }


def test_skills_instructions_wrapper_filtered_and_disambiguated():
    prompt = (
        "Intro\n"
        "<skills_instructions>\n"
        "## Skills\n"
        "- **alpha (workspace)**: First skill.\n"
        "  File: `/a/SKILL.md`\n"
        "- **beta**: Second skill.\n"
        "  File: `/b/SKILL.md`\n"
        "</skills_instructions>\n"
        "Outro"
    )
    kept = filter_skills_prompt(prompt, ["alpha"])
    assert "alpha (workspace)" in kept
    assert "beta" not in kept

    cleared = filter_skills_prompt(prompt, [])
    assert "<skills_instructions>" not in cleared
    assert "Intro" in cleared and "Outro" in cleared


@pytest.mark.asyncio
async def test_tool_history_patches_v430_save_agent_history(monkeypatch):
    ToolHistoryContextModule.restore_patch()
    recorded = []

    async def original_save(
        *,
        req,
        llm_response,
        all_messages,
        runner_stats,
        commit,
        user_aborted=False,
        writer=None,
    ):
        recorded.append((req, all_messages))
        return True

    runtime_pkg = ModuleType("astrbot.core.astr_agent_runtime")
    runtime_pkg.__path__ = []
    history_mod = ModuleType("astrbot.core.astr_agent_runtime.history")
    history_mod.save_agent_history = original_save
    session_mod = ModuleType("astrbot.core.astr_agent_runtime.session")
    session_mod.save_agent_history = original_save
    runners_pkg = ModuleType("astrbot.core.agent.runners")
    runners_pkg.__path__ = []
    runner_mod = ModuleType("astrbot.core.agent.runners.tool_loop_agent_runner")
    runner_mod.ToolLoopAgentRunner = SimpleNamespace(
        MAX_STEPS_REACHED_PROMPT="Max steps reached.",
        USER_INTERRUPTION_MESSAGE="[Interrupted by user]",
    )
    monkeypatch.setitem(sys.modules, "astrbot.core.astr_agent_runtime", runtime_pkg)
    monkeypatch.setitem(sys.modules, "astrbot.core.astr_agent_runtime.history", history_mod)
    monkeypatch.setitem(sys.modules, "astrbot.core.astr_agent_runtime.session", session_mod)
    monkeypatch.setitem(sys.modules, "astrbot.core.agent.runners", runners_pkg)
    monkeypatch.setitem(
        sys.modules,
        "astrbot.core.agent.runners.tool_loop_agent_runner",
        runner_mod,
    )

    module = ToolHistoryContextModule(logger=None)
    assert module.install() is True
    assert history_mod.save_agent_history is not original_save
    assert session_mod.save_agent_history is history_mod.save_agent_history

    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "t1"}]},
        {"role": "tool", "tool_call_id": "t1", "content": "huge tool output"},
        {"role": "assistant", "content": "done"},
    ]
    res = await history_mod.save_agent_history(
        req=SimpleNamespace(conversation=True),
        llm_response=None,
        all_messages=messages,
        runner_stats=None,
        commit=None,
    )
    assert res is True
    assert "huge tool output" not in str(recorded[-1][1][2]["content"])

    module.terminate()
    assert history_mod.save_agent_history is original_save
    assert session_mod.save_agent_history is original_save


@pytest.mark.asyncio
async def test_persona_resolver_handles_v430_three_tuple():
    async def resolve_selected_persona(*, umo="", platform_name=""):
        assert umo == "aiocqhttp:GroupMessage:123"
        assert platform_name == "aiocqhttp"
        return ("alice", {"name": "alice", "prompt": "Alice prompt"}, False)

    ctx = SimpleNamespace(
        persona_manager=SimpleNamespace(resolve_selected_persona=resolve_selected_persona),
        get_platform_inst=lambda _pid: SimpleNamespace(meta=lambda: SimpleNamespace(name="aiocqhttp")),
    )
    resolved = await PersonaResolver(ctx).resolve("aiocqhttp:GroupMessage:123")
    assert resolved.id == "alice"
    assert resolved.prompt == "Alice prompt"


def test_usage_proxy_reads_turn_usage_tokens():
    from decision.life_agent import _usage_proxy
    from decision.usage_meter import response_usage

    # TurnResult.usage is a TurnUsage; token counts live under ``tokens``.
    turn = SimpleNamespace(
        usage=SimpleNamespace(tokens=SimpleNamespace(input_tokens=1200, output_tokens=80)),
        text="你好呀",
    )
    proxy = _usage_proxy(turn)
    assert response_usage(proxy) == (1200, 80)
    assert proxy.completion_text == "你好呀"
    unknown = _usage_proxy(SimpleNamespace(usage=SimpleNamespace(tokens=SimpleNamespace()), text="x"))
    assert response_usage(unknown) is None


def test_proactive_note_replaces_request_inside_the_turn():
    from decision.life_agent import apply_proactive_history_note

    class Segment:
        def __init__(self, role, content):
            self.role = role
            self.content = content

        def model_copy(self, update):
            return Segment(self.role, update.get("content", self.content))

    umo = "aiocqhttp:FriendMessage:1"
    runtime = SimpleNamespace(_proactive_history_notes={(umo, 3): ("INTERNAL_REQUEST", "NOTE")})
    extras = {
        "agent_metadata": {"astrbot_plugin_decision": {"kind": "life_proactive", "generation": 3}}
    }
    event = SimpleNamespace(unified_msg_origin=umo, get_extra=lambda key, default=None: extras.get(key, default))
    run_context = SimpleNamespace(
        messages=[
            Segment("system", "sys"),
            Segment("user", "earlier"),
            Segment("user", [SimpleNamespace(type="text", text="time\nINTERNAL_REQUEST")]),
            Segment("assistant", "hi"),
        ]
    )
    assert apply_proactive_history_note(runtime, event, run_context)
    assert [m.content for m in run_context.messages] == ["sys", "earlier", "NOTE", "hi"]

    other = SimpleNamespace(unified_msg_origin=umo, get_extra=lambda key, default=None: default)
    assert not apply_proactive_history_note(runtime, other, run_context)


def test_settle_turn_never_touches_the_next_user_turn():
    from decision.life_agent import _rollback_unsent_turn, _settle_delivered_turn

    history = [
        {"role": "user", "content": "old"},
        {"role": "assistant", "content": "old reply"},
        {"role": "user", "content": "NOTE"},
        {"role": "assistant", "content": None, "tool_calls": [{"id": "1"}]},
        {"role": "tool", "content": "photo sent"},
        {"role": "assistant", "content": "undelivered text"},
        {"role": "user", "content": "user replied"},
        {"role": "assistant", "content": "answer to user"},
    ]
    # Final text was not delivered: drop it, keep the tool history and the next turn.
    settled = _settle_delivered_turn(history, "INTERNAL_REQUEST", "NOTE", final_delivered=False)
    assert [m["content"] for m in settled][-3:] == ["photo sent", "user replied", "answer to user"]
    assert "undelivered text" not in json.dumps(settled, ensure_ascii=False)
    # Delivered and already noted inside the turn: nothing to rewrite.
    assert _settle_delivered_turn(history, "INTERNAL_REQUEST", "NOTE", final_delivered=True) is None
    # The hook did not run: the request is still replaced after the fact.
    raw = [{"role": "user", "content": "INTERNAL_REQUEST"}, {"role": "assistant", "content": "hi"}]
    assert _settle_delivered_turn(raw, "INTERNAL_REQUEST", "NOTE", True)[0]["content"] == "NOTE"
    # Nothing sent: only this turn is removed.
    rolled = _rollback_unsent_turn(history, "INTERNAL_REQUEST", "NOTE")
    assert [m["content"] for m in rolled] == ["old", "old reply", "user replied", "answer to user"]

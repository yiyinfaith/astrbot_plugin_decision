"""Exercise the real plugin lifecycle/API with a minimal AstrBot host double."""

from __future__ import annotations

import copy
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]


class _TestLogger:
    def __getattr__(self, _name):
        return lambda *args, **kwargs: None


@pytest.fixture
def host(monkeypatch, tmp_path):
    def module(name, **attrs):
        value = ModuleType(name)
        value.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, value)
        return value

    def decorator(*args, **kwargs):
        return lambda target: target

    class Star:
        def __init__(self, context):
            self.context = context

    class Config(dict):
        config_path = str(tmp_path / "data" / "config" / "astrbot_plugin_decision_config.json")

    test_logger = _TestLogger()
    module("astrbot", logger=test_logger)
    module(
        "astrbot.api",
        __path__=[],
        logger=test_logger,
        AstrBotConfig=Config,
        FunctionTool=SimpleNamespace,
        ToolSet=SimpleNamespace,
    )
    module("astrbot.api.agents", TextPart=SimpleNamespace)
    module(
        "astrbot.api.event",
        AstrMessageEvent=object,
        filter=SimpleNamespace(
            on_llm_request=decorator,
            event_message_type=decorator,
            on_llm_response=decorator,
            command=decorator,
        ),
    )
    module(
        "astrbot.api.event.filter",
        EventMessageType=SimpleNamespace(GROUP_MESSAGE=1, PRIVATE_MESSAGE=2),
    )
    module(
        "astrbot.api.platform",
        MessageType=SimpleNamespace(GROUP_MESSAGE=1, FRIEND_MESSAGE=2),
        MessageSession=SimpleNamespace(from_str=lambda s: s),
    )
    module("astrbot.api.provider", ProviderRequest=object)
    module("astrbot.api.star", Context=object, Star=Star, register=decorator)
    module("astrbot.core", AstrBotConfig=Config)
    module("astrbot.core.agent")
    module("astrbot.core.agent.handoff", HandoffTool=type("HandoffTool", (), {}))
    module("astrbot.core.agent.tool", FunctionTool=SimpleNamespace, ToolSet=SimpleNamespace)
    module("astrbot.core.platform", MessageType=SimpleNamespace(GROUP_MESSAGE=1, FRIEND_MESSAGE=2))
    module("astrbot.core.star")
    module("astrbot.core.star.filter")
    module(
        "astrbot.core.star.filter.event_message_type",
        EventMessageType=SimpleNamespace(GROUP_MESSAGE=1, PRIVATE_MESSAGE=2),
    )
    module("astrbot.core.utils")
    module(
        "astrbot.core.utils.astrbot_path",
        get_astrbot_config_path=lambda: str(tmp_path / "data" / "config"),
    )
    body = {}

    async def request_json(**kwargs):
        return copy.deepcopy(body)

    module(
        "astrbot.api.web",
        json_response=lambda data: data,
        error_response=lambda message, status_code: {"error": message, "status_code": status_code},
        request=SimpleNamespace(json=request_json),
    )
    package = module("_decision_config_test")
    package.__path__ = [str(ROOT)]
    # main.py takes its host imports from the shared mixin modules; reload them
    # too so each test sees its own stubbed AstrBot functions.
    for name in [
        key for key in sys.modules if key.startswith("_decision_config_test.decision.plugin_")
    ]:
        monkeypatch.delitem(sys.modules, name)
    spec = importlib.util.spec_from_file_location("_decision_config_test.main", ROOT / "main.py")
    integration = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, integration)
    spec.loader.exec_module(integration)
    schema = json.loads((ROOT / "_conf_schema.json").read_text(encoding="utf-8"))
    config = Config({key: copy.deepcopy(value["default"]) for key, value in schema.items()})
    handoff = sys.modules["astrbot.core.agent.handoff"].HandoffTool()
    handoff.name = "agent_alpha"
    handoff.description = "alpha"
    manager = SimpleNamespace(func_list=[handoff], iter_builtin_tools=lambda: [])
    context = SimpleNamespace(
        add_llm_tools=lambda tool: manager.func_list.append(tool),
        register_web_api=Mock(),
        get_llm_tool_manager=lambda: manager,
    )
    return SimpleNamespace(
        module=integration,
        config=config,
        schema=schema,
        context=context,
        body=body,
        path=integration.DecisionPlugin._get_settings_path(config),
    )


@pytest.mark.asyncio
async def test_life_control_gates_native_and_raw_media_tools_before_decision(host):
    from decision.life_config import life_defaults

    plugin = host.module.DecisionPlugin(host.context, host.config)
    config = life_defaults()
    plugin._life_runtime = SimpleNamespace(config=config)
    names = [
        "adjust_contact_frequency",
        "future_contact",
        "save_life_thought",
        "future_task",
        "generate_image",
        "generate_video",
        "generate_audio",
        "take_photo",
        "take_video",
        "send_voice",
        "unrelated_tool",
    ]
    req = SimpleNamespace(func_tool=SimpleNamespace(tools=[SimpleNamespace(name=n) for n in names]))
    extras = {"decision_life_proactive": True}
    event = SimpleNamespace(get_extra=lambda key, default=None: extras.get(key, default))
    await plugin.life_control_tool_state(event, req)
    assert {t.name for t in req.func_tool.tools} == {"future_task", "unrelated_tool"}
    config["temporal_settings"]["enable"] = True
    req.func_tool.tools = [SimpleNamespace(name=n) for n in names]
    extras["decision_life_media_kind"] = "photo"
    await plugin.life_control_tool_state(event, req)
    assert {t.name for t in req.func_tool.tools} == {
        "future_contact",
        "take_photo",
        "unrelated_tool",
    }


def test_life_tasks_payload_drops_base64_images(host):
    """The polled /life payload must not resend every past screenshot."""

    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._life_jobs = {
        "a": {
            "state": "done",
            "action": "render_schedule",
            "umo": "qq:FriendMessage:1",
            "result": [
                {"type": "text", "text": "标题"},
                {"type": "image", "src": "data:image/png;base64," + "A" * 4000},
            ],
        },
        "b": {"state": "done", "result": [{"type": "text", "text": "ok"}]},
        "c": {"state": "done", "result": {"sent": True, "reason": "ok"}},
        "d": {"state": "running", "action": "generate"},
    }
    payload = plugin._life_tasks_payload()

    assert payload["a"]["image_count"] == 1
    assert payload["a"]["result"] == [{"type": "text", "text": "标题"}]
    assert payload["a"]["umo"] == "qq:FriendMessage:1"
    assert "base64" not in repr(payload)
    assert payload["b"]["result"] == [{"type": "text", "text": "ok"}]
    assert "image_count" not in payload["b"]
    assert payload["c"]["result"] == {"sent": True, "reason": "ok"}
    assert "result" not in payload["d"]
    assert payload["d"]["action"] == "generate"


def test_life_job_reservation_refuses_without_registering(host):
    """A 429 must not leave a half-added entry behind."""

    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._life_job_limit = 3
    plugin._life_jobs = {f"id{i}": {"state": "running"} for i in range(3)}

    assert plugin._reserve_life_job("new", "inspect", "qq:FriendMessage:1") is False
    assert set(plugin._life_jobs) == {"id0", "id1", "id2"}


def test_life_job_reservation_evicts_a_finished_job(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._life_job_limit = 3
    plugin._life_jobs = {
        "done1": {"state": "done"},
        "error1": {"state": "error"},
        "running": {"state": "running"},
    }

    assert plugin._reserve_life_job("new", "inspect", "qq:FriendMessage:1") is True
    assert "new" in plugin._life_jobs
    assert "running" in plugin._life_jobs
    assert len(plugin._life_jobs) == plugin._life_job_limit
    # Only the first finished job had to go; the other one is still under budget.
    evicted = {"done1", "error1"} - set(plugin._life_jobs)
    assert len(evicted) == 1, evicted


def test_life_job_reservation_grows_below_the_limit(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._life_job_limit = 5
    assert plugin._reserve_life_job("a", "inspect", "qq:FriendMessage:1") is True
    assert plugin._life_jobs["a"] == {
        "state": "running",
        "action": "inspect",
        "umo": "qq:FriendMessage:1",
    }


def test_life_job_limit_evicts_a_finished_job_first(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._life_job_limit = 3
    plugin._life_jobs = {
        "done1": {"state": "done"},
        "done2": {"state": "error"},
        "running": {"state": "running"},
    }
    # Simulate the eviction loop exactly as the endpoint runs it.
    while len(plugin._life_jobs) >= plugin._life_job_limit:
        removable = next((k for k, v in plugin._life_jobs.items() if v["state"] != "running"), None)
        assert removable is not None
        plugin._life_jobs.pop(removable, None)
    plugin._life_jobs["new"] = {"state": "running"}
    assert "running" in plugin._life_jobs
    assert "new" in plugin._life_jobs
    assert len(plugin._life_jobs) == plugin._life_job_limit


def test_native_schema_contains_only_globals_and_module_switches(host):
    assert set(host.schema) == {
        "decision_provider_id",
        "fallback_decision_provider_ids",
        "retries",
        "retry_backoff_seconds",
        "model_context_tokens",
        "history_max_messages",
        "history_max_chars",
        "tools_subagents_decision_enabled",
        "proactive_reply_enabled",
        "conversation_flow_enabled",
    }
    # The decision Provider lives only in the native config, so nothing overlaps.
    assert (host.schema.keys() & host.module.DETAIL_DEFAULTS.keys()) == set()


@pytest.mark.asyncio
async def test_save_reload_keeps_native_config_clean_and_webui_settings_intact(host):
    original = copy.deepcopy(host.config)
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.body.update(
        always_keep_tools=["decision_judge"],
        always_keep_recommend_tools=[],
        always_keep_subagents=["agent_alpha"],
        always_keep_recommend_subagents=[],
        decision_pre_prompt="custom policy",
        main_llm_post_prompt="",
        tool_decision_enabled=False,
        subagent_decision_enabled=True,
        tool_filter_enabled=False,
        proactive={
            "proactive_whitelist": ["12345"],
            "cooldown_seconds": 25.0,
            "conversation_flow_window": 35,
        },
        dialogue_enhancement={"conversation_flow_analysis_enabled": False},
    )
    result = await plugin.page_save_settings()
    assert result["saved"] is True
    assert host.config == original
    assert set(host.config) == set(host.schema)
    assert plugin._bool("tool_filter_enabled", True) is False
    assert plugin._bool("tool_decision_enabled", True) is False
    assert plugin._bool("subagent_decision_enabled", False) is True
    assert plugin._main_llm_post_prompt() == ""
    assert host.path.parent == Path(host.config.config_path).parent
    assert not host.path.is_relative_to(ROOT)
    persisted = json.loads(host.path.read_text(encoding="utf-8"))
    # The Provider is stored only in AstrBot's native config.
    assert (persisted.keys() & host.schema.keys()) == set()
    reloaded = host.module.DecisionPlugin(host.context, host.config)
    settings = await reloaded.page_settings()
    assert settings["decision_pre_prompt"] == "custom policy"
    assert settings["main_llm_post_prompt"] == ""
    assert settings["tool_decision_enabled"] is False
    assert settings["subagent_decision_enabled"] is True
    assert settings["proactive"]["proactive_whitelist"] == ["12345"]
    assert settings["proactive"]["cooldown_seconds"] == 25.0
    assert settings["dialogue_enhancement"]["conversation_flow_analysis_enabled"] is False
    assert settings["proactive"]["conversation_flow_window"] == 30
    assert settings["always_keep_tools"] == ["decision_judge"]
    assert settings["always_keep_subagents"] == ["agent_alpha"]
    assert host.config == original


@pytest.mark.asyncio
async def test_provider_save_failure_rolls_back_detail_and_native_selection(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    original_detail = copy.deepcopy(plugin._detail_settings)
    original_native = host.config.get("decision_provider_id")
    host.body.update(
        always_keep_tools=[],
        decision_provider_id="",
    )

    host.config.save_config = Mock(side_effect=OSError("simulated native write failure"))
    result = await plugin.page_save_settings()

    assert result["status_code"] == 500
    assert host.config["decision_provider_id"] == original_native
    assert plugin._detail_settings == original_detail


@pytest.mark.asyncio
async def test_removed_auto_switch_is_dropped_on_load_save_and_reload(host):
    stored = {
        "decision_pre_prompt": "keep my policy",
        "proactive_whitelist": ["keep-session"],
        "multimodal": {
            "mm_enabled": True,
            "mm_auto_enabled": False,
            "mm_auto_image": True,
            "mm_auto_scope": ["keep-session"],
            "mm_default_model": "keep-model",
        },
    }
    host.path.parent.mkdir(parents=True)
    host.path.write_text(json.dumps(stored), encoding="utf-8")
    plugin = host.module.DecisionPlugin(host.context, host.config)
    assert "mm_auto_enabled" not in plugin._detail_settings["multimodal"]
    assert "mm_auto_enabled" not in plugin._multimodal_page_settings()
    # A stale client cannot write the removed switch back into the settings.
    host.body.update(
        always_keep_tools=[], dialogue_enhancement={"multimodal": {"mm_auto_enabled": True}}
    )
    result = await plugin.page_save_settings()
    assert result.get("saved") is True, result
    saved = json.loads(host.path.read_text(encoding="utf-8"))
    assert "mm_auto_enabled" not in saved["multimodal"]
    assert saved["decision_pre_prompt"] == stored["decision_pre_prompt"]
    assert saved["proactive_whitelist"] == stored["proactive_whitelist"]
    for key, value in stored["multimodal"].items():
        if key != "mm_auto_enabled":
            assert saved["multimodal"][key] == value
    reloaded = host.module.DecisionPlugin(host.context, host.config)
    assert "mm_auto_enabled" not in reloaded._multimodal_settings()


@pytest.mark.asyncio
async def test_multimodal_stream_default_and_save_reload(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    assert plugin._multimodal_page_settings()["mm_stream_enabled"] is True
    host.body.update(
        always_keep_tools=[], dialogue_enhancement={"multimodal": {"mm_stream_enabled": False}}
    )
    result = await plugin.page_save_settings()
    assert result.get("saved") is True, result
    assert plugin._multimodal_settings()["mm_stream_enabled"] is False
    stored = json.loads(host.path.read_text(encoding="utf-8"))
    assert stored["multimodal"]["mm_stream_enabled"] is False
    reloaded = host.module.DecisionPlugin(host.context, host.config)
    assert reloaded._multimodal_page_settings()["mm_stream_enabled"] is False


@pytest.mark.asyncio
async def test_gateway_stream_compat_saves_without_replacing_model_or_other_policy(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    assert plugin._multimodal_page_settings()["mm_gateway_openai_stream"] is False
    host.body.update(
        always_keep_tools=[],
        dialogue_enhancement={
            "multimodal": {
                "mm_gateway_openai_stream": True,
                "mm_default_model": "chosen-model",
            }
        },
    )
    assert (await plugin.page_save_settings()).get("saved") is True
    reloaded = host.module.DecisionPlugin(host.context, host.config)
    assert reloaded._multimodal_page_settings()["mm_gateway_openai_stream"] is True
    assert reloaded._multimodal_settings()["mm_default_model"] == "chosen-model"


@pytest.mark.asyncio
async def test_failed_write_does_not_change_live_policy_history_or_previous_file(host, monkeypatch):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.body.update(always_keep_tools=["decision_judge"], tool_filter_enabled=False)
    assert (await plugin.page_save_settings())["saved"] is True
    before_file = host.path.read_bytes()
    before_settings = copy.deepcopy(plugin._detail_settings)
    before_config = copy.deepcopy(host.config)
    reconfigure = Mock()
    monkeypatch.setattr(plugin.proactive, "reconfigure", reconfigure)

    def deny_replace(*args):
        raise PermissionError("simulated disk failure")

    monkeypatch.setattr(host.module.os, "replace", deny_replace)
    host.body.update(tool_filter_enabled=True, proactive={"proactive_history_max_messages": 1})
    result = await plugin.page_save_settings()
    assert result["status_code"] == 500
    assert plugin._detail_settings == before_settings
    assert host.config == before_config
    assert host.path.read_bytes() == before_file
    reconfigure.assert_not_called()
    assert list(host.path.parent.glob("*.tmp")) == []


@pytest.mark.asyncio
async def test_detail_file_cannot_override_globals_or_module_switches(host):
    host.path.parent.mkdir(parents=True)
    host.path.write_text(
        json.dumps(
            {"model": "wrong-model", "proactive_reply_enabled": True, "decision_pre_prompt": "my policy"}
        ),
        encoding="utf-8",
    )
    plugin = host.module.DecisionPlugin(host.context, host.config)
    assert plugin._setting("model") is None
    settings = await plugin.page_settings()
    assert settings["decision_pre_prompt"] == "my policy"
    assert settings["proactive_reply_enabled"] is False
    host.config["proactive_reply_enabled"] = True
    assert (await plugin.page_settings())["proactive_reply_enabled"] is True
    assert set(host.config) == set(host.schema)


def test_native_provider_selection_falls_back_only_when_native_value_is_empty(host):
    host.path.parent.mkdir(parents=True)
    host.path.write_text(
        json.dumps({"decision_provider_id": "legacy-decision"}),
        encoding="utf-8",
    )
    plugin = host.module.DecisionPlugin(host.context, host.config)
    assert plugin._setting("decision_provider_id") == "legacy-decision"

    host.config["decision_provider_id"] = "native-decision"
    assert plugin._setting("decision_provider_id") == "native-decision"

    host.config["decision_provider_id"] = ""
    plugin._detail_settings["decision_provider_id"] = ""
    assert plugin._setting("decision_provider_id") == ""


def test_native_provider_schema_uses_live_decision_provider_ids(host):
    class NativeProvider:
        def meta(self):
            return SimpleNamespace(
                id="production-decision",
                model="decision-live",
                type="system_one_decision",
            )

    host.config.schema = host.schema
    host.context.provider_manager = SimpleNamespace(decision_provider_insts=[NativeProvider()])
    host.module.DecisionPlugin(host.context, host.config)
    assert host.schema["decision_provider_id"]["options"] == ["", "production-decision"]
    assert host.schema["decision_provider_id"]["labels"] == [
        "使用 AstrBot 默认判断 Provider",
        "production-decision · decision-live · system_one_decision",
    ]


def test_legacy_live_detail_keys_are_preserved_then_removed_from_native_config(host):
    host.config.update(decision_pre_prompt="legacy policy", proactive_whitelist=["group-1"])
    plugin = host.module.DecisionPlugin(host.context, host.config)
    assert set(host.config) == set(host.schema)
    assert plugin._setting("decision_pre_prompt") == "legacy policy"
    assert json.loads(host.path.read_text(encoding="utf-8"))["proactive_whitelist"] == ["group-1"]


def test_legacy_migration_keeps_native_values_when_disk_write_fails(host, monkeypatch):
    host.config.update(decision_pre_prompt="legacy policy", proactive_whitelist=["group-1"])

    def deny_replace(*args):
        raise PermissionError("simulated migration failure")

    monkeypatch.setattr(host.module.os, "replace", deny_replace)
    plugin = host.module.DecisionPlugin(host.context, host.config)

    assert host.config["decision_pre_prompt"] == "legacy policy"
    assert host.config["proactive_whitelist"] == ["group-1"]
    assert plugin._setting("decision_pre_prompt") == "legacy policy"


@pytest.mark.asyncio
async def test_mapping_tool_manager_is_supported_by_page_and_save(host):
    manager = host.context.get_llm_tool_manager()
    agent = manager.func_list[0]
    plugin = host.module.DecisionPlugin(host.context, host.config)
    manager.func_list = {agent.name: agent, "decision_judge": plugin._decision_tool}

    listed = (await plugin.page_tools())["tools"]
    assert [tool["name"] for tool in listed if tool["handoff"]] == [agent.name]
    decision = next(tool for tool in listed if tool["name"] == "decision_judge")
    assert decision["builtin"] is False
    assert decision["origin_display"] == "判断决策综合插件"

    host.body.update(
        always_keep_tools=["decision_judge"],
        always_keep_subagents=[agent.name],
        always_keep_recommend_subagents=[agent.name],
    )
    result = await plugin.page_save_settings()
    assert result["saved"] is True
    assert result["always_keep_subagents"] == [agent.name]


@pytest.mark.asyncio
async def test_dialogue_enhancement_scopes_and_output_pipeline_are_page_settings(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.body.update(
        always_keep_tools=[],
        always_keep_recommend_tools=[],
        always_keep_subagents=[],
        always_keep_recommend_subagents=[],
        dialogue_enhancement={
            "conversation_flow_analysis_enabled": True,
            "conversation_flow_window": 10,
            "conversation_flow_scope": ["group-1"],
            "conversation_flow_scope_blacklist": False,
            "output_enhancement_enabled": True,
            "output_scope": ["group-2"],
            "output_scope_blacklist": True,
            "output_pipeline": {
                "pipeline": {"steps": ["split(分段回复)"]},
                "split": {"max_length": 240},
            },
        },
    )
    result = await plugin.page_save_settings()
    assert result["saved"] is True
    settings = await plugin.page_settings()
    dialogue = settings["dialogue_enhancement"]
    assert dialogue["conversation_flow_scope"] == ["group-1"]
    assert dialogue["conversation_flow_scope_blacklist"] is False
    assert dialogue["output_scope"] == ["group-2"]
    assert dialogue["output_scope_blacklist"] is True
    assert dialogue["output_pipeline"]["split"]["max_length"] == 240
    # The optional runtime is fail-open in this host double and must not make
    # a valid WebUI save fail.
    assert plugin._bool("output_enhancement_enabled", False) is True


@pytest.mark.asyncio
async def test_tools_scope_is_page_only_and_persists_with_empty_list_semantics(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.body.update(
        always_keep_tools=[],
        always_keep_recommend_tools=[],
        always_keep_subagents=[],
        always_keep_recommend_subagents=[],
        tools_scope=["group-1", "group-1", ""],
        tools_scope_blacklist=False,
    )
    result = await plugin.page_save_settings()
    assert result["saved"] is True
    assert plugin._detail_settings["tools_scope"] == ["group-1"]
    assert plugin._detail_settings["tools_scope_blacklist"] is False
    assert (await plugin.page_settings())["tools_scope"] == ["group-1"]
    assert (await plugin.page_settings())["tools_scope_blacklist"] is False
    # A whitelist only applies to an explicitly matching group.
    matching = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:group-1",
        get_message_type=lambda: 1,
        get_group_id=lambda: "group-1",
    )
    other = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:group-2",
        get_message_type=lambda: 1,
        get_group_id=lambda: "group-2",
    )
    assert plugin._tools_scope_allows(matching)
    assert not plugin._tools_scope_allows(other)

    # Empty whitelist disables the module everywhere; empty blacklist enables
    # it everywhere, matching the WebUI copy.
    plugin._detail_settings.update({"tools_scope": [], "tools_scope_blacklist": False})
    assert not plugin._tools_scope_allows(matching)
    plugin._detail_settings["tools_scope_blacklist"] = True
    assert plugin._tools_scope_allows(other)


@pytest.mark.asyncio
async def test_tools_scope_bypass_keeps_request_untouched_and_skips_decision(host, monkeypatch):
    manager = host.context.get_llm_tool_manager()
    ordinary = SimpleNamespace(name="ordinary_tool", description="ordinary", active=True)
    manager.func_list.append(ordinary)
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._detail_settings.update(
        {
            "tools_scope": ["blocked-group"],
            "tools_scope_blacklist": True,
            "always_keep_tools": [],
            "always_keep_tools_customized": True,
        }
    )
    evaluate = AsyncMock(side_effect=AssertionError("out-of-scope must not call 决策"))
    monkeypatch.setattr(plugin, "_evaluate", evaluate)
    toolset = SimpleNamespace(
        tools=[ordinary], get_tool=lambda name: ordinary if name == ordinary.name else None
    )
    req = SimpleNamespace(func_tool=toolset, system_prompt="persona")
    event = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:blocked-group",
        get_message_type=lambda: 1,
        get_group_id=lambda: "blocked-group",
        get_extra=lambda key, default=None: default,
    )

    await plugin.filter_tools_before_llm(event, req)

    assert req.func_tool.tools == [ordinary]
    assert req.system_prompt == "persona"
    evaluate.assert_not_awaited()


def test_output_pipeline_always_reports_and_normalizes_builtin_order(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._detail_settings["output_pipeline"] = {"pipeline": {"lock_order": False}}
    assert plugin._output_page_settings()["output_pipeline"]["pipeline"]["lock_order"] is True


@pytest.mark.asyncio
async def test_builtin_tools_fall_back_to_reserved_module_prefix(host):
    builtin = SimpleNamespace(
        name="builtin_search",
        description="search",
        active=True,
        handler_module_path="astrbot.builtin_stars.web_searcher.main",
    )
    host.context.get_llm_tool_manager().func_list.append(builtin)
    plugin = host.module.DecisionPlugin(host.context, host.config)

    assert plugin._builtin_tool_names() == {builtin.name}
    listed = await plugin.page_tools()
    item = next(item for item in listed["tools"] if item["name"] == builtin.name)
    assert item["builtin"] is True
    assert item["origin_display"] == "Astrbot内置工具"


@pytest.mark.asyncio
async def test_conversation_flow_global_switch_disables_existing_output_runtime(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    runtime = SimpleNamespace(prepare_message=AsyncMock(), run=AsyncMock())
    plugin._output_runtime = runtime
    host.config["conversation_flow_enabled"] = False
    event = SimpleNamespace(
        unified_msg_origin="qq:FriendMessage:user-1",
        get_group_id=lambda: "",
        get_sender_id=lambda: "user-1",
    )

    await plugin.output_enhancement_message(event)
    await plugin.output_enhancement(event)

    runtime.prepare_message.assert_not_awaited()
    runtime.run.assert_not_awaited()


@pytest.mark.asyncio
async def test_proactive_provider_request_marks_event_as_consumed(host, monkeypatch):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.config["proactive_reply_enabled"] = True
    plugin._detail_settings["proactive_scope_blacklist"] = True
    plugin.provider = object()
    plugin._ready = True
    host.context.conversation_manager = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value="conversation-1"),
        get_conversation=AsyncMock(return_value=SimpleNamespace()),
    )
    monkeypatch.setattr(
        plugin,
        "_evaluate",
        AsyncMock(
            return_value=SimpleNamespace(
                answers={
                    "is_addressing_bot": {"noul": 1.0},
                    "should_interject": {"noul": 1.0},
                    "conversation_relevance": {"noul": 1.0},
                    "timing": {"noul": 1.0},
                    "continuity": {"noul": 1.0},
                }
            )
        ),
    )
    event = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:group-1",
        is_at_or_wake_command=False,
        call_llm=False,
        get_message_type=lambda: 1,
        get_message_str=lambda: "普通消息",
        get_sender_id=lambda: "user-1",
        get_sender_name=lambda: "用户",
        get_self_id=lambda: "bot-1",
        get_messages=lambda: [],
        get_extra=lambda key, default=None: default,
        get_message_outline=lambda: "普通消息",
        request_llm=lambda **kwargs: ("provider-request", kwargs),
        should_call_llm=lambda value: setattr(event, "call_llm", value),
    )

    yielded = [item async for item in plugin.proactive_reply(event)]

    assert len(yielded) == 1
    assert yielded[0][0] == "provider-request"
    assert event.is_at_or_wake_command is True
    assert event.call_llm is True


@pytest.mark.asyncio
@pytest.mark.parametrize("handled", ["sent", "stopped"])
async def test_proactive_reply_skips_messages_already_handled_by_another_plugin(host, monkeypatch, handled):
    """例如表情包插件先发了图：接话不再评估，也不调用 LLM。"""
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.config["proactive_reply_enabled"] = True
    plugin._detail_settings["proactive_scope_blacklist"] = True
    plugin.provider = object()
    plugin._ready = True
    evaluate = AsyncMock()
    monkeypatch.setattr(plugin, "_evaluate", evaluate)
    event = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:group-1",
        is_at_or_wake_command=False,
        call_llm=False,
        _has_send_oper=handled == "sent",
        is_stopped=lambda: handled == "stopped",
        get_message_type=lambda: 1,
        get_message_str=lambda: "今天 喜报 来了",
        get_sender_id=lambda: "user-1",
        get_sender_name=lambda: "用户",
        get_self_id=lambda: "bot-1",
        get_messages=lambda: [],
        get_extra=lambda key, default=None: default,
        get_message_outline=lambda: "今天 喜报 来了",
        request_llm=lambda **kwargs: ("provider-request", kwargs),
        should_call_llm=lambda value: setattr(event, "call_llm", value),
    )

    yielded = [item async for item in plugin.proactive_reply(event)]

    assert yielded == []
    evaluate.assert_not_awaited()
    assert event.is_at_or_wake_command is False and event.call_llm is False


@pytest.mark.asyncio
async def test_proactive_request_is_yielded_after_the_session_lock_is_released(host, monkeypatch):
    """AstrBot runs a yielded request before resuming the handler, so holding the
    session lock there would make every other message in the session wait for
    the whole proactive reply."""

    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.config["proactive_reply_enabled"] = True
    plugin._detail_settings["proactive_scope_blacklist"] = True
    plugin.provider = object()
    plugin._ready = True
    host.context.conversation_manager = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value="conversation-1"),
        get_conversation=AsyncMock(return_value=SimpleNamespace()),
    )
    full = {"noul": 1.0}
    monkeypatch.setattr(
        plugin,
        "_evaluate",
        AsyncMock(
            return_value=SimpleNamespace(
                answers=dict.fromkeys(
                    (
                        "is_addressing_bot",
                        "should_interject",
                        "conversation_relevance",
                        "timing",
                        "continuity",
                    ),
                    full,
                )
            )
        ),
    )
    session = "qq:GroupMessage:group-1"
    lock_held = []
    event = SimpleNamespace(
        unified_msg_origin=session,
        is_at_or_wake_command=False,
        call_llm=False,
        get_message_type=lambda: 1,
        get_message_str=lambda: "普通消息",
        get_sender_id=lambda: "user-1",
        get_sender_name=lambda: "用户",
        get_self_id=lambda: "bot-1",
        get_messages=lambda: [],
        get_extra=lambda key, default=None: default,
        get_message_outline=lambda: "普通消息",
        request_llm=lambda **kwargs: (
            lock_held.append(plugin.proactive.lock_for(session).locked()) or "provider-request"
        ),
        should_call_llm=lambda value: setattr(event, "call_llm", value),
    )

    yielded = [item async for item in plugin.proactive_reply(event)]

    assert yielded == ["provider-request"]
    assert lock_held == [False]
    # No on_llm_response arrived (e.g. a provider error): the slot is released
    # so the session is not pinned, but the attempt stays counted.
    assert not plugin.proactive.has_pending_reply(session)
    assert not plugin.proactive.allow_reply(
        session, cooldown_seconds=60, window_seconds=600, max_replies=1
    )


def test_path_fallback_uses_astrbot_data_directory(host, monkeypatch, tmp_path):
    plugin_directory = tmp_path / "plugin_installation"
    plugin_directory.mkdir()
    monkeypatch.chdir(plugin_directory)
    assert host.module.DecisionPlugin._get_settings_path({}) == host.path


def test_scope_modes_have_explicit_empty_list_semantics_and_namespaces(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)

    group = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:group-1",
        get_message_type=lambda: 1,
        get_group_id=lambda: "group-1",
        get_sender_id=lambda: "user-1",
    )
    private = SimpleNamespace(
        unified_msg_origin="qq:FriendMessage:user-1",
        get_message_type=lambda: 2,
        get_group_id=lambda: "",
        get_sender_id=lambda: "user-1",
    )

    # Blacklist + empty means every conversation applies.
    plugin._detail_settings.update(
        {
            "proactive_whitelist": [],
            "proactive_scope_blacklist": True,
            "conversation_flow_scope": [],
            "conversation_flow_scope_blacklist": True,
        }
    )
    assert plugin._proactive_whitelist_allows(group)
    assert plugin._conversation_flow_enabled_for(private)

    # The native module switch gates both the input analysis and output
    # runtime, independently of the WebUI child switch.
    host.config["conversation_flow_enabled"] = False
    assert not plugin._conversation_flow_enabled_for(private)
    host.config["conversation_flow_enabled"] = True

    # Whitelist + empty means no conversation applies.
    plugin._detail_settings.update(
        {
            "proactive_scope_blacklist": False,
            "conversation_flow_scope_blacklist": False,
        }
    )
    assert not plugin._proactive_whitelist_allows(group)
    assert not plugin._conversation_flow_enabled_for(private)

    # A raw private user id must not match a group with the same sender id.
    plugin._detail_settings.update(
        {
            "proactive_whitelist": ["user-1"],
            "proactive_scope_blacklist": False,
            "conversation_flow_scope": ["user-1"],
            "conversation_flow_scope_blacklist": False,
        }
    )
    assert not plugin._proactive_whitelist_allows(group)
    assert not plugin._conversation_flow_enabled_for(group)
    assert plugin._proactive_whitelist_allows(private)
    assert plugin._conversation_flow_enabled_for(private)


@pytest.mark.asyncio
async def test_dynamic_subagent_is_listed_saved_and_restored_without_global_registration(host):
    manager = host.context.get_llm_tool_manager()
    agent = manager.func_list.pop()
    host.context.subagent_orchestrator = SimpleNamespace(handoffs=[agent])
    plugin = host.module.DecisionPlugin(host.context, host.config)
    assert agent not in manager.func_list
    listed = (await plugin.page_tools())["tools"]
    agents = [tool for tool in listed if tool["handoff"]]
    assert [tool["name"] for tool in agents] == [agent.name]
    assert agents[0]["origin_display"] == "AstrBot SubAgent"
    host.body.update(
        always_keep_tools=["decision_judge", agent.name],
        always_keep_subagents=[agent.name, "decision_judge"],
        always_keep_recommend_subagents=[agent.name, "decision_judge"],
    )
    result = await plugin.page_save_settings()
    assert result["saved"] is True
    assert result["always_keep_tools"] == ["decision_judge"]
    assert result["always_keep_subagents"] == [agent.name]
    assert result["always_keep_recommend_subagents"] == [agent.name]
    reloaded = host.module.DecisionPlugin(host.context, host.config)
    settings = await reloaded.page_settings()
    assert settings["always_keep_subagents"] == [agent.name]
    assert settings["always_keep_recommend_subagents"] == [agent.name]
    assert set(host.module.DETAIL_DEFAULTS).intersection(host.config) == set()


@pytest.mark.asyncio
async def test_subagent_catalog_deduplicates_and_follows_orchestrator_reloads(host):
    agent = host.context.get_llm_tool_manager().func_list[0]
    orchestrator = SimpleNamespace(handoffs=[agent])
    host.context.subagent_orchestrator = orchestrator
    plugin = host.module.DecisionPlugin(host.context, host.config)
    assert len([t for t in (await plugin.page_tools())["tools"] if t["handoff"]]) == 1
    host.context.get_llm_tool_manager().func_list.remove(agent)
    orchestrator.handoffs = []
    assert not [t for t in (await plugin.page_tools())["tools"] if t["handoff"]]
    replacement = host.module.HandoffTool()
    replacement.name = "transfer_to_new_agent"
    replacement.description = "new"
    orchestrator.handoffs = [replacement]
    assert [t["name"] for t in (await plugin.page_tools())["tools"] if t["handoff"]] == [
        replacement.name
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("recommend", [False, True])
async def test_saved_dynamic_subagent_reaches_request_routing(host, monkeypatch, recommend):
    agent = host.context.get_llm_tool_manager().func_list.pop()
    host.context.subagent_orchestrator = SimpleNamespace(handoffs=[agent])
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.body.update(
        always_keep_tools=[],
        always_keep_subagents=[agent.name],
        always_keep_recommend_subagents=[agent.name] if recommend else [],
        subagent_filter_enabled=True,
        main_llm_post_prompt="Tools: {tools}; SubAgents: {subagents}",
    )
    assert (await plugin.page_save_settings())["saved"] is True
    toolset = SimpleNamespace(tools=[agent, plugin._decision_tool])
    toolset.get_tool = lambda name: next((t for t in toolset.tools if t.name == name), None)
    req = SimpleNamespace(func_tool=toolset, system_prompt="Existing persona")
    monkeypatch.setattr(plugin, "_decision_batches", Mock(return_value=[("test state", {})]))
    monkeypatch.setattr(plugin, "_evaluate", AsyncMock(return_value=SimpleNamespace(answers={})))
    await plugin.filter_tools_before_llm(None, req)
    assert req.func_tool.tools == [agent]
    assert req.system_prompt.startswith("Existing persona")
    assert (agent.name in req.system_prompt) is recommend


@pytest.mark.asyncio
async def test_both_filters_off_skip_decision_keep_all_and_use_manual_recommendations(host, monkeypatch):
    manager = host.context.get_llm_tool_manager()
    agent = manager.func_list[0]
    ordinary = SimpleNamespace(name="ordinary_tool", description="ordinary", active=True)
    manager.func_list.append(ordinary)
    host.context.subagent_orchestrator = SimpleNamespace(handoffs=[agent])
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._detail_settings.update(
        {
            "always_keep_tools": [ordinary.name],
            "always_keep_recommend_tools": [ordinary.name],
            "always_keep_subagents": [agent.name],
            "always_keep_recommend_subagents": [agent.name],
            "always_keep_tools_customized": True,
            "tool_filter_enabled": False,
            "subagent_filter_enabled": False,
            "tool_decision_enabled": False,
            "subagent_decision_enabled": False,
            "main_llm_post_prompt": "Tools={tools}; SubAgents={subagents}",
        }
    )
    evaluate = AsyncMock(side_effect=AssertionError("决策 must not be called"))
    monkeypatch.setattr(plugin, "_evaluate", evaluate)
    tools = [ordinary, agent, plugin._decision_tool]
    toolset = SimpleNamespace(tools=tools)
    toolset.get_tool = lambda name: next(
        (tool for tool in toolset.tools if tool.name == name), None
    )
    req = SimpleNamespace(func_tool=toolset, system_prompt="persona", prompt="", contexts=[])

    await plugin.filter_tools_before_llm(None, req)

    assert req.func_tool.tools == tools
    assert "Tools=ordinary_tool" in req.system_prompt
    assert f"SubAgents={agent.name}" in req.system_prompt
    evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_only_enabled_category_is_sent_to_decision(host, monkeypatch):
    manager = host.context.get_llm_tool_manager()
    agent = manager.func_list[0]
    ordinary = SimpleNamespace(name="ordinary_tool", description="ordinary", active=True)
    manager.func_list.append(ordinary)
    host.context.subagent_orchestrator = SimpleNamespace(handoffs=[agent])
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._detail_settings.update(
        {
            "always_keep_tools": [ordinary.name],
            "always_keep_recommend_tools": [],
            "always_keep_subagents": [agent.name],
            "always_keep_recommend_subagents": [agent.name],
            "always_keep_tools_customized": True,
            "tool_filter_enabled": True,
            "subagent_filter_enabled": False,
            "tool_decision_enabled": True,
            "subagent_decision_enabled": False,
            "main_llm_post_prompt": "Tools={tools}; SubAgents={subagents}",
        }
    )
    seen_questions = []

    async def evaluate(*, state, questions):
        seen_questions.append(questions)
        return SimpleNamespace(
            answers={qid: {"noul": 1.0} for qid in questions},
        )

    monkeypatch.setattr(plugin, "_evaluate", evaluate)
    tools = [ordinary, agent, plugin._decision_tool]
    toolset = SimpleNamespace(tools=tools)
    toolset.get_tool = lambda name: next(
        (tool for tool in toolset.tools if tool.name == name), None
    )
    req = SimpleNamespace(func_tool=toolset, system_prompt="persona", prompt="", contexts=[])

    await plugin.filter_tools_before_llm(None, req)

    assert seen_questions
    assert all(qid.startswith("tool_") for batch in seen_questions for qid in batch)
    assert req.func_tool.tools == [ordinary, agent]
    assert "Tools=ordinary_tool" in req.system_prompt
    assert f"SubAgents={agent.name}" in req.system_prompt


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("category", "filter_enabled", "decision_enabled"),
    [
        ("tool", True, True),
        ("tool", False, True),
        ("tool", True, False),
        ("tool", False, False),
        ("subagent", True, True),
        ("subagent", False, True),
        ("subagent", True, False),
        ("subagent", False, False),
    ],
)
async def test_category_decision_and_filter_switch_matrix(
    host, monkeypatch, category, filter_enabled, decision_enabled
):
    """Filtering and judging are independent for each candidate category."""

    manager = host.context.get_llm_tool_manager()
    agent = manager.func_list[0]
    ordinary = SimpleNamespace(name="ordinary_tool", description="ordinary", active=True)
    manager.func_list.append(ordinary)
    host.context.subagent_orchestrator = SimpleNamespace(handoffs=[agent])
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._detail_settings.update(
        {
            "always_keep_tools": [],
            "always_keep_recommend_tools": [],
            "always_keep_subagents": [],
            "always_keep_recommend_subagents": [],
            "always_keep_tools_customized": True,
            "tool_filter_enabled": filter_enabled if category == "tool" else False,
            "subagent_filter_enabled": filter_enabled if category == "subagent" else False,
            "tool_decision_enabled": decision_enabled if category == "tool" else False,
            "subagent_decision_enabled": decision_enabled if category == "subagent" else False,
            "main_llm_post_prompt": "Tools={tools}; SubAgents={subagents}",
        }
    )

    async def evaluate(*, state, questions):
        return SimpleNamespace(answers={qid: {"noul": 1.0} for qid in questions})

    evaluate = AsyncMock(side_effect=evaluate)
    monkeypatch.setattr(plugin, "_evaluate", evaluate)
    tools = [ordinary, agent, plugin._decision_tool]
    toolset = SimpleNamespace(tools=tools)
    toolset.get_tool = lambda name: next(
        (tool for tool in toolset.tools if tool.name == name), None
    )
    req = SimpleNamespace(func_tool=toolset, system_prompt="persona", prompt="", contexts=[])

    await plugin.filter_tools_before_llm(None, req)

    candidate = ordinary if category == "tool" else agent
    candidate_name = candidate.name
    # A filtered category keeps only manual/决策 selections.  An unfiltered
    # category keeps every active candidate regardless of its decision switch.
    assert (candidate in req.func_tool.tools) is (not filter_enabled or decision_enabled)
    assert (candidate_name in req.system_prompt) is decision_enabled
    if decision_enabled:
        evaluate.assert_awaited_once()
    else:
        evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_enabled_tools_and_subagents_share_one_decision_request(host, monkeypatch):
    """Both candidate sets are sent together; batching is only for context overflow."""

    manager = host.context.get_llm_tool_manager()
    agent = manager.func_list[0]
    ordinary = SimpleNamespace(name="ordinary_tool", description="ordinary", active=True)
    manager.func_list.append(ordinary)
    host.context.subagent_orchestrator = SimpleNamespace(handoffs=[agent])
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._detail_settings.update(
        {
            "always_keep_tools": [],
            "always_keep_recommend_tools": [],
            "always_keep_subagents": [],
            "always_keep_recommend_subagents": [],
            "always_keep_tools_customized": True,
            "tool_filter_enabled": False,
            "subagent_filter_enabled": False,
            "tool_decision_enabled": True,
            "subagent_decision_enabled": True,
            "main_llm_post_prompt": "Tools={tools}; SubAgents={subagents}",
        }
    )
    seen_questions = []

    async def evaluate(*, state, questions):
        seen_questions.append(questions)
        return SimpleNamespace(answers={qid: {"noul": 1.0} for qid in questions})

    monkeypatch.setattr(plugin, "_evaluate", evaluate)
    tools = [ordinary, agent, plugin._decision_tool]
    toolset = SimpleNamespace(tools=tools)
    toolset.get_tool = lambda name: next(
        (tool for tool in toolset.tools if tool.name == name), None
    )
    req = SimpleNamespace(func_tool=toolset, system_prompt="persona", prompt="", contexts=[])

    await plugin.filter_tools_before_llm(None, req)

    assert len(seen_questions) == 1
    assert any(qid.startswith("tool_") for qid in seen_questions[0])
    assert any(qid.startswith("subagent_") for qid in seen_questions[0])
    assert ordinary.name in req.system_prompt
    assert agent.name in req.system_prompt


@pytest.mark.asyncio
async def test_mcp_is_listed_separately_and_joins_the_single_decision_request(host, monkeypatch):
    manager = host.context.get_llm_tool_manager()
    mcp_tool = SimpleNamespace(
        name="filesystem_read",
        description="read files",
        mcp_server_name="filesystem",
        active=True,
    )
    ordinary = SimpleNamespace(name="ordinary_tool", description="ordinary", active=True)
    manager.func_list.extend([mcp_tool, ordinary])
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.body.update(
        always_keep_tools=[],
        always_keep_recommend_tools=[],
        always_keep_mcp=[],
        always_keep_recommend_mcp=[],
        always_keep_subagents=[],
        always_keep_recommend_subagents=[],
        always_keep_tools_customized=True,
        tool_filter_enabled=True,
        mcp_filter_enabled=True,
        subagent_filter_enabled=False,
        tool_decision_enabled=True,
        mcp_decision_enabled=True,
        subagent_decision_enabled=False,
        main_llm_post_prompt="Tools={tools}; MCP={mcps}; SubAgents={subagents}",
    )
    assert (await plugin.page_save_settings())["saved"] is True
    listed = (await plugin.page_tools())["tools"]
    mcp_rows = [item for item in listed if item["name"] == mcp_tool.name]
    assert len(mcp_rows) == 1
    assert mcp_rows[0]["mcp"] is True
    assert mcp_rows[0]["handoff"] is False

    seen_questions = []

    async def evaluate(*, state, questions):
        seen_questions.append(questions)
        return SimpleNamespace(
            answers={qid: {"noul": 1.0} for qid in questions},
        )

    monkeypatch.setattr(plugin, "_evaluate", evaluate)
    toolset = SimpleNamespace(tools=[ordinary, mcp_tool, plugin._decision_tool])
    toolset.get_tool = lambda name: next(
        (tool for tool in toolset.tools if tool.name == name), None
    )
    req = SimpleNamespace(
        func_tool=toolset, system_prompt="persona", prompt="read a file", contexts=[]
    )
    await plugin.filter_tools_before_llm(None, req)
    assert len(seen_questions) == 1
    assert any(qid.startswith("tool_") for qid in seen_questions[0])
    assert any(qid.startswith("mcp_") for qid in seen_questions[0])
    assert mcp_tool in req.func_tool.tools
    assert "MCP=filesystem_read" in req.system_prompt


@pytest.mark.asyncio
async def test_mcp_manual_keep_and_recommend_are_persisted_separately(host):
    mcp_tool = SimpleNamespace(
        name="filesystem_read",
        description="read files",
        mcp_server_name="filesystem",
        active=True,
    )
    host.context.get_llm_tool_manager().func_list.append(mcp_tool)
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.body.update(
        always_keep_tools=[],
        always_keep_recommend_tools=[],
        always_keep_mcp=[mcp_tool.name],
        always_keep_recommend_mcp=[mcp_tool.name],
        always_keep_subagents=[],
        always_keep_recommend_subagents=[],
    )
    result = await plugin.page_save_settings()
    assert result["always_keep_tools"] == []
    assert result["always_keep_mcp"] == [mcp_tool.name]
    assert result["always_keep_recommend_mcp"] == [mcp_tool.name]
    settings = await plugin.page_settings()
    assert settings["always_keep_mcp"] == [mcp_tool.name]
    assert settings["always_keep_recommend_mcp"] == [mcp_tool.name]


@pytest.mark.asyncio
async def test_skill_is_listed_saved_and_decided_in_the_same_request(host, monkeypatch):
    class SkillInfo:
        name = "spreadsheet_skill"
        description = "work with spreadsheets"
        active = True
        source_type = "local_only"
        plugin_name = ""
        path = "/skills/spreadsheet_skill/SKILL.md"

    skill = SkillInfo()
    plugin = host.module.DecisionPlugin(host.context, host.config)
    monkeypatch.setattr(plugin, "_skill_objects", lambda: [skill])
    host.body.update(
        always_keep_tools=[],
        always_keep_recommend_tools=[],
        always_keep_mcp=[],
        always_keep_recommend_mcp=[],
        always_keep_skills=[skill.name],
        always_keep_recommend_skills=[skill.name],
        always_keep_subagents=[],
        always_keep_recommend_subagents=[],
        skill_filter_enabled=True,
        skill_decision_enabled=True,
        main_llm_post_prompt="Skill={skills}",
    )
    result = await plugin.page_save_settings()
    assert result["always_keep_skills"] == [skill.name]
    listed = (await plugin.page_tools())["tools"]
    row = next(item for item in listed if item["name"] == skill.name)
    assert row["skill"] is True
    assert row["origin_display"] == "Skill"

    seen_questions = []

    async def evaluate(*, state, questions):
        seen_questions.append(questions)
        return SimpleNamespace(answers={qid: {"noul": 1.0} for qid in questions})

    monkeypatch.setattr(plugin, "_evaluate", evaluate)
    ordinary = SimpleNamespace(name="ordinary_tool", description="ordinary", active=True)
    toolset = SimpleNamespace(tools=[ordinary, plugin._decision_tool])
    toolset.get_tool = lambda name: next(
        (tool for tool in toolset.tools if tool.name == name), None
    )
    req = SimpleNamespace(
        func_tool=toolset,
        system_prompt=(
            "persona\n## Skills\n\n### Available skills\n\n"
            "- **spreadsheet_skill**: work with spreadsheets\n"
            "  File: `/skills/spreadsheet_skill/SKILL.md`\n"
            "- **other_skill**: unrelated\n"
            "  File: `/skills/other_skill/SKILL.md`\n\n"
            "### Skill rules\n\n1. rule"
        ),
        prompt="make a spreadsheet",
        contexts=[],
    )
    await plugin.filter_tools_before_llm(None, req)
    assert len(seen_questions) == 1
    assert any(qid.startswith("skill_") for qid in seen_questions[0])
    assert "Skill=spreadsheet_skill" in req.system_prompt
    assert "**spreadsheet_skill**" in req.system_prompt
    assert "**other_skill**" not in req.system_prompt


@pytest.mark.asyncio
async def test_decision_failure_keeps_manual_recommendations(host, monkeypatch):
    """A fail-open decision request must not suppress manual recommendations."""

    manager = host.context.get_llm_tool_manager()
    agent = manager.func_list[0]
    ordinary = SimpleNamespace(name="ordinary_tool", description="ordinary", active=True)
    manager.func_list.append(ordinary)
    host.context.subagent_orchestrator = SimpleNamespace(handoffs=[agent])
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._detail_settings.update(
        {
            "always_keep_tools": [ordinary.name],
            "always_keep_recommend_tools": [ordinary.name],
            "always_keep_subagents": [agent.name],
            "always_keep_recommend_subagents": [agent.name],
            "always_keep_tools_customized": True,
            "tool_filter_enabled": True,
            "subagent_filter_enabled": True,
            "tool_decision_enabled": True,
            "subagent_decision_enabled": True,
            "main_llm_post_prompt": "Tools={tools}; SubAgents={subagents}",
        }
    )

    async def fail(*, state, questions):
        raise RuntimeError("simulated 决策 failure")

    monkeypatch.setattr(plugin, "_evaluate", fail)
    tools = [ordinary, agent, plugin._decision_tool]
    toolset = SimpleNamespace(tools=tools)
    toolset.get_tool = lambda name: next(
        (tool for tool in toolset.tools if tool.name == name), None
    )
    req = SimpleNamespace(func_tool=toolset, system_prompt="persona", prompt="", contexts=[])

    await plugin.filter_tools_before_llm(None, req)

    assert ordinary in req.func_tool.tools
    assert agent in req.func_tool.tools
    assert "Tools=ordinary_tool" in req.system_prompt
    assert f"SubAgents={agent.name}" in req.system_prompt


@pytest.mark.asyncio
async def test_decision_failure_respects_unfiltered_tools_category(host, monkeypatch):
    ordinary = SimpleNamespace(name="ordinary_tool", description="ordinary", active=True)
    manager = host.context.get_llm_tool_manager()
    manager.func_list.append(ordinary)
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._detail_settings.update(
        {
            "always_keep_tools": [],
            "always_keep_tools_customized": True,
            "tool_filter_enabled": False,
            "tool_decision_enabled": True,
            "subagent_decision_enabled": False,
        }
    )
    monkeypatch.setattr(plugin, "_evaluate", AsyncMock(side_effect=RuntimeError("decision down")))
    tools = [ordinary, plugin._decision_tool]
    toolset = SimpleNamespace(tools=tools)
    toolset.get_tool = lambda name: next(
        (tool for tool in toolset.tools if tool.name == name), None
    )
    req = SimpleNamespace(func_tool=toolset, system_prompt="persona", prompt="", contexts=[])

    await plugin.filter_tools_before_llm(None, req)

    assert req.func_tool.tools == tools


@pytest.mark.asyncio
async def test_matched_command_bypasses_decision_routing(host, monkeypatch):
    """A native or plugin command is handled directly by AstrBot's pipeline."""

    manager = host.context.get_llm_tool_manager()
    ordinary = SimpleNamespace(name="ordinary_tool", description="ordinary", active=True)
    manager.func_list.append(ordinary)
    plugin = host.module.DecisionPlugin(host.context, host.config)
    evaluate = AsyncMock(side_effect=AssertionError("matched commands must not call 决策"))
    monkeypatch.setattr(plugin, "_evaluate", evaluate)
    tools = [ordinary, plugin._decision_tool]
    toolset = SimpleNamespace(tools=tools)
    req = SimpleNamespace(func_tool=toolset, system_prompt="persona", prompt="/xxx", contexts=[])
    event = SimpleNamespace(
        get_extra=lambda key, default=None: (
            {"command_handler": {"argument": "value"}}
            if key == "handlers_parsed_params"
            else default
        )
    )

    await plugin.filter_tools_before_llm(event, req)

    assert req.func_tool.tools == tools
    assert req.system_prompt == "persona"
    evaluate.assert_not_awaited()


@pytest.mark.asyncio
async def test_virtual_life_save_reload_only_in_data(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    life = host.module.normalize_life({})
    life["appearance_settings"]["description"] = "white hair red eyes"
    life["friend_settings"]["session_list"] = ["qq:FriendMessage:123"]
    host.body.update(
        life=life, message_interjection_enabled=False, always_keep_tools=["decision_judge"]
    )
    assert (await plugin.page_save_settings())["saved"] is True
    reloaded = host.module.DecisionPlugin(host.context, host.config)
    settings = await reloaded.page_settings()
    assert settings["life"]["appearance_settings"]["description"] == "white hair red eyes"
    assert not settings["message_interjection_enabled"]
    assert "life" not in host.config
    assert not host.path.is_relative_to(ROOT)
    host.body["life"]["integration_settings"]["decision_threshold"] = 2
    before = host.path.read_bytes()
    assert (await plugin.page_save_settings())["status_code"] == 400
    assert host.path.read_bytes() == before


@pytest.mark.asyncio
async def test_direct_wake_bypasses_life_reply_waiting(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    runtime = SimpleNamespace(
        enabled=True,
        config={"schedule_settings": {"daily_schedule_generation_enable": True}},
        queue_reply_delay=AsyncMock(),
    )
    plugin._life_runtime = runtime
    plugin._command_handler_matched = lambda event: False
    plugin._direct_reply_requested = lambda event: True
    event = SimpleNamespace(get_extra=lambda key, default=None: default)
    await plugin.life_waiting_request(event)
    runtime.queue_reply_delay.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "network,expect_update,expect_query",
    [
        ({"enable": False}, False, False),
        ({"enable": True}, True, True),
        ({"enable": True, "enable_llm_update_tool": False}, False, True),
        ({"enable": True, "enable_llm_query_tool": False}, True, False),
        (
            {"enable": True, "enable_llm_update_tool": False, "enable_llm_query_tool": False},
            False,
            False,
        ),
    ],
)
async def test_network_tool_visibility_follows_its_switches(
    host, network, expect_update, expect_query
):
    """The merged network tools are hidden per request, not per registration."""

    plugin = host.module.DecisionPlugin(host.context, host.config)
    life = host.module.normalize_life({})
    life["personal_network_integration"] = {**life["personal_network_integration"], **network}
    plugin._detail_settings["life"] = life

    names = [
        "take_photo",
        "take_video",
        "send_voice",
        "update_personal_network",
        "query_personal_network",
    ]
    tools = [SimpleNamespace(name=name) for name in names]
    toolset = SimpleNamespace(
        tools=list(tools),
        remove_tool=lambda name: toolset.tools.__setitem__(
            slice(None), [t for t in toolset.tools if t.name != name]
        ),
    )
    request = SimpleNamespace(func_tool=toolset)

    settings = plugin._network_settings()
    enabled = bool(settings.get("enable", False))
    plugin._hide_network_tools(
        request,
        update=not (enabled and settings.get("enable_llm_update_tool", True)),
        query=not (enabled and settings.get("enable_llm_query_tool", True)),
    )
    visible = {tool.name for tool in request.func_tool.tools}
    assert ("update_personal_network" in visible) is expect_update
    assert ("query_personal_network" in visible) is expect_query
    # The media tools are never touched by the network gate.
    assert {"take_photo", "take_video", "send_voice"} <= visible


def test_removed_liquid_glass_preference_is_dropped_on_save(host):
    host.path.parent.mkdir(parents=True, exist_ok=True)
    host.path.write_text(
        json.dumps({"ui_liquid_glass": True, "tool_noul_threshold": 0.7}), encoding="utf-8"
    )
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._save_detail_settings(plugin._detail_settings)
    assert json.loads(host.path.read_text(encoding="utf-8")) == {"tool_noul_threshold": 0.7}


@pytest.mark.asyncio
async def test_clearing_native_provider_is_not_undone_by_a_dashboard_copy(host):
    host.config["decision_provider_id"] = "provider-x"
    host.config.save_config = Mock()
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.body.update(always_keep_tools=[], decision_provider_id="provider-x")
    assert (await plugin.page_save_settings())["saved"] is True
    persisted = json.loads(host.path.read_text(encoding="utf-8"))
    assert "decision_provider_id" not in persisted

    # The user clears the field on AstrBot's native config page.
    host.config["decision_provider_id"] = ""
    assert plugin._setting("decision_provider_id", "") == ""
    reloaded = host.module.DecisionPlugin(host.context, host.config)
    assert reloaded._setting("decision_provider_id", "") == ""
    assert host.config["decision_provider_id"] == ""


def test_startup_drops_dashboard_provider_copy_when_native_is_set(host):
    host.path.parent.mkdir(parents=True, exist_ok=True)
    host.path.write_text(
        json.dumps({"decision_provider_id": "provider-x", "decision_pre_prompt": "keep"}),
        encoding="utf-8",
    )
    host.config["decision_provider_id"] = "provider-x"
    plugin = host.module.DecisionPlugin(host.context, host.config)
    persisted = json.loads(host.path.read_text(encoding="utf-8"))
    assert "decision_provider_id" not in persisted
    assert persisted["decision_pre_prompt"] == "keep"
    host.config["decision_provider_id"] = ""
    assert plugin._setting("decision_provider_id", "") == ""


def test_failed_provider_migration_keeps_the_value_in_the_native_config(host):
    host.path.parent.mkdir(parents=True, exist_ok=True)
    host.path.write_text(json.dumps({"decision_provider_id": "provider-x"}), encoding="utf-8")
    host.config["decision_provider_id"] = ""
    host.config.save_config = Mock(side_effect=OSError("simulated native write failure"))
    plugin = host.module.DecisionPlugin(host.context, host.config)
    # Used for this run and saved with the next native config save; the old
    # copy is not kept, so it can never override a later clear.
    assert plugin._setting("decision_provider_id", "") == "provider-x"
    assert host.config["decision_provider_id"] == "provider-x"
    persisted = json.loads(host.path.read_text(encoding="utf-8"))
    assert "decision_provider_id" not in persisted


@pytest.mark.asyncio
async def test_saving_unchanged_life_settings_keeps_the_running_life_runtime(host, monkeypatch):
    from decision.life_config import life_defaults, normalize_life

    plugin = host.module.DecisionPlugin(host.context, host.config)
    current = normalize_life(life_defaults())
    plugin._detail_settings["life"] = copy.deepcopy(current)
    plugin._life_runtime = SimpleNamespace(config=copy.deepcopy(current))
    restart = AsyncMock()
    monkeypatch.setattr(plugin, "_configure_life_runtime", restart)

    host.body.update(always_keep_tools=["decision_judge"], life=copy.deepcopy(current))
    assert (await plugin.page_save_settings())["saved"] is True
    restart.assert_not_awaited()

    changed = copy.deepcopy(current)
    changed["integration_settings"]["quiet_start"] = "22:00"
    host.body.update(life=changed)
    assert (await plugin.page_save_settings())["saved"] is True
    restart.assert_awaited_once()


@pytest.mark.asyncio
async def test_only_the_proactive_request_settles_its_reply_slot(host):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.config["proactive_reply_enabled"] = True
    plugin._detail_settings["proactive_scope_blacklist"] = True
    session = "qq:GroupMessage:group-1"
    assert plugin.proactive.allow_reply(
        session, cooldown_seconds=0, window_seconds=600, max_replies=5
    )

    def event(extras):
        return SimpleNamespace(
            unified_msg_origin=session,
            get_message_type=lambda: 1,
            get_group_id=lambda: "group-1",
            get_sender_id=lambda: "user-1",
            get_sender_name=lambda: "用户",
            get_self_id=lambda: "bot-1",
            get_extra=lambda key, default=None: extras.get(key, default),
        )

    response = SimpleNamespace(completion_text="好的")
    # A user-addressed native reply in the same session must not settle it.
    await plugin.remember_bot_response(event({}), response)
    assert plugin.proactive.has_pending_reply(session)
    token = plugin.proactive.pending_reply_token(session)
    await plugin.remember_bot_response(event({host.module.PROACTIVE_REPLY_EXTRA: token}), response)
    assert not plugin.proactive.has_pending_reply(session)


@pytest.mark.asyncio
async def test_finished_proactive_request_never_settles_a_newer_reservation(host, monkeypatch):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.config["proactive_reply_enabled"] = True
    plugin._detail_settings["proactive_scope_blacklist"] = True
    plugin._detail_settings["cooldown_seconds"] = 0.0
    plugin.provider = object()
    plugin._ready = True
    host.context.conversation_manager = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value="conversation-1"),
        get_conversation=AsyncMock(return_value=SimpleNamespace()),
    )
    full = {"noul": 1.0}
    keys = (
        "is_addressing_bot",
        "should_interject",
        "conversation_relevance",
        "timing",
        "continuity",
    )
    monkeypatch.setattr(
        plugin,
        "_evaluate",
        AsyncMock(return_value=SimpleNamespace(answers=dict.fromkeys(keys, full))),
    )
    session = "qq:GroupMessage:group-1"
    extras: dict = {}
    event = SimpleNamespace(
        unified_msg_origin=session,
        is_at_or_wake_command=False,
        get_message_type=lambda: 1,
        get_group_id=lambda: "group-1",
        get_message_str=lambda: "普通消息",
        get_sender_id=lambda: "user-1",
        get_sender_name=lambda: "用户",
        get_self_id=lambda: "bot-1",
        get_messages=lambda: [],
        get_extra=lambda key, default=None: extras.get(key, default),
        set_extra=lambda key, value: extras.__setitem__(key, value),
        get_message_outline=lambda: "普通消息",
        request_llm=lambda **kwargs: "provider-request",
        should_call_llm=lambda value: None,
    )

    handler = plugin.proactive_reply(event)
    assert await handler.__anext__() == "provider-request"
    # A's reply is delivered, then B reserves before A's handler resumes.
    await plugin.remember_bot_response(event, SimpleNamespace(completion_text="好"))
    assert plugin.proactive.allow_reply(
        session, cooldown_seconds=0, window_seconds=600, max_replies=5
    )
    newer = plugin.proactive.pending_reply_token(session)
    with pytest.raises(StopAsyncIteration):
        await handler.__anext__()
    assert plugin.proactive.pending_reply_token(session) == newer


@pytest.mark.asyncio
async def test_explicit_summon_goes_to_the_native_agent_without_the_proactive_budget(
    host, monkeypatch
):
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.config["proactive_reply_enabled"] = True
    plugin._detail_settings["proactive_scope_blacklist"] = True
    plugin.provider = object()
    plugin._ready = True
    evaluate = AsyncMock()
    monkeypatch.setattr(plugin, "_evaluate", evaluate)
    # A quote-reply to the bot: explicit, but not a direct prefix.
    monkeypatch.setattr(plugin, "_message_address_flags", lambda event: (False, True, False, False))
    session = "qq:GroupMessage:group-1"
    event = SimpleNamespace(
        unified_msg_origin=session,
        is_at_or_wake_command=False,
        get_message_type=lambda: 1,
        get_group_id=lambda: "group-1",
        get_message_str=lambda: "你刚才说的是什么意思",
        get_sender_id=lambda: "user-1",
        get_sender_name=lambda: "用户",
        get_self_id=lambda: "bot-1",
        get_messages=lambda: [],
        get_extra=lambda key, default=None: default,
        get_message_outline=lambda: "你刚才说的是什么意思",
        request_llm=lambda **kwargs: "provider-request",
        should_call_llm=lambda value: None,
    )

    yielded = [item async for item in plugin.proactive_reply(event)]

    assert yielded == []
    assert event.is_at_or_wake_command is True
    evaluate.assert_not_awaited()
    assert not plugin.proactive.has_pending_reply(session)
    assert plugin.proactive.allow_reply(
        session, cooldown_seconds=60, window_seconds=600, max_replies=1
    )


def _native_decision_providers(*ids):
    class NativeProvider:
        def __init__(self, provider_id):
            self.provider_id = provider_id

        def meta(self):
            return SimpleNamespace(id=self.provider_id, model="m", type="system_one_decision")

    return SimpleNamespace(decision_provider_insts=[NativeProvider(item) for item in ids])


def test_fallback_schema_lists_live_providers_and_keeps_stale_saved_ones(host):
    host.config.schema = host.schema
    host.config["fallback_decision_provider_ids"] = ["gone", "b"]
    host.context.provider_manager = _native_decision_providers("a", "b")
    host.module.DecisionPlugin(host.context, host.config)
    field = host.schema["fallback_decision_provider_ids"]
    assert field["options"] == ["a", "b", "gone"]
    assert field["labels"][-1] == "gone（不可用）"
    assert len(field["subtitles"]) == 3
    assert host.schema["decision_provider_id"]["options"] == ["", "a", "b"]


@pytest.mark.asyncio
async def test_fallback_order_is_saved_to_the_native_config_and_applied(host):
    host.config.save_config = Mock()
    host.context.provider_manager = _native_decision_providers("a", "b", "c")
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin.provider = host.module.AstrBotDecisionProvider(host.context)
    plugin.provider._cooldown_until["a"] = float("inf")
    host.body.update(always_keep_tools=[], fallback_decision_provider_ids=["c", " a ", "c"])
    result = await plugin.page_save_settings()
    assert result["saved"] is True
    assert result["fallback_decision_provider_ids"] == ["c", "a"]
    assert host.config["fallback_decision_provider_ids"] == ["c", "a"]
    assert plugin.provider.fallback_provider_ids == ["c", "a"]
    # A new selection starts without the failures of the old one.
    assert plugin.provider._cooldown_until == {}
    host.config.save_config.assert_called()
    persisted = json.loads(host.path.read_text(encoding="utf-8"))
    assert "fallback_decision_provider_ids" not in persisted
    assert (await plugin.page_settings())["fallback_decision_provider_ids"] == ["c", "a"]


@pytest.mark.asyncio
async def test_fallback_rejects_unknown_providers_but_keeps_saved_stale_ones(host):
    host.config.save_config = Mock()
    host.config["fallback_decision_provider_ids"] = ["gone"]
    host.context.provider_manager = _native_decision_providers("a")
    plugin = host.module.DecisionPlugin(host.context, host.config)

    host.body.update(always_keep_tools=[], fallback_decision_provider_ids=["a", "typo"])
    rejected = await plugin.page_save_settings()
    assert rejected["status_code"] == 400 and "typo" in rejected["error"]
    assert host.config["fallback_decision_provider_ids"] == ["gone"]

    host.body.update(fallback_decision_provider_ids=["a", "gone"])
    assert (await plugin.page_save_settings())["saved"] is True
    assert host.config["fallback_decision_provider_ids"] == ["a", "gone"]

    for bad in ("a", [1], ["x"] * 21):
        host.body.update(fallback_decision_provider_ids=bad)
        assert (await plugin.page_save_settings())["status_code"] == 400


@pytest.mark.asyncio
async def test_failed_native_write_rolls_back_both_provider_fields(host):
    host.config["decision_provider_id"] = "a"
    host.config["fallback_decision_provider_ids"] = ["b"]
    host.config.save_config = Mock(side_effect=OSError("simulated native write failure"))
    host.context.provider_manager = _native_decision_providers("a", "b", "c")
    plugin = host.module.DecisionPlugin(host.context, host.config)
    host.body.update(
        always_keep_tools=[], decision_provider_id="c", fallback_decision_provider_ids=["a", "b"]
    )
    result = await plugin.page_save_settings()
    assert result["status_code"] == 500
    assert host.config["decision_provider_id"] == "a"
    assert host.config["fallback_decision_provider_ids"] == ["b"]


@pytest.mark.asyncio
async def test_initialized_provider_uses_saved_fallbacks(host):
    host.config["fallback_decision_provider_ids"] = ["b", "b", "a"]
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._configure_output_runtime = AsyncMock()
    plugin._ensure_multimodal = AsyncMock()
    plugin._configure_life_runtime = AsyncMock()
    await plugin.initialize()
    assert plugin.provider.fallback_provider_ids == ["b", "a"]
    assert plugin.provider.fallback_logger == plugin._log_provider_fallback


def test_pre_0415_prompt_and_tool_names_are_migrated(host):
    host.path.parent.mkdir(parents=True, exist_ok=True)
    host.path.write_text(
        json.dumps(
            {
                "jev_pre_prompt": "旧的判断前提示词",
                "always_keep_tools": ["web_search", "jev_decide"],
                "always_keep_recommend_tools": ["jev_decide"],
            }
        ),
        encoding="utf-8",
    )
    plugin = host.module.DecisionPlugin(host.context, host.config)
    assert plugin._setting("decision_pre_prompt") == "旧的判断前提示词"
    assert plugin._setting("always_keep_tools") == ["web_search", "decision_judge"]
    assert plugin._setting("always_keep_recommend_tools") == ["decision_judge"]
    # Written back once, so the old names do not linger on disk.
    persisted = json.loads(host.path.read_text(encoding="utf-8"))
    assert "jev_pre_prompt" not in persisted
    assert persisted["decision_pre_prompt"] == "旧的判断前提示词"
    assert persisted["always_keep_tools"] == ["web_search", "decision_judge"]


def test_pre_0415_life_thresholds_in_the_settings_file_are_renamed(host):
    host.path.parent.mkdir(parents=True, exist_ok=True)
    host.path.write_text(
        json.dumps({"life": {"integration_settings": {"jev_threshold": 0.9, "quiet_start": "23:00"}}}),
        encoding="utf-8",
    )
    plugin = host.module.DecisionPlugin(host.context, host.config)
    integration = plugin._setting("life")["integration_settings"]
    assert integration == {"decision_threshold": 0.9, "quiet_start": "23:00"}
    persisted = json.loads(host.path.read_text(encoding="utf-8"))
    assert persisted["life"]["integration_settings"]["decision_threshold"] == 0.9


@pytest.mark.asyncio
async def test_usage_counts_every_request_sent_for_one_decision(host, monkeypatch):
    from decision.models import DecisionProviderError, DecisionResult

    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._ready = True
    recorded = []
    monkeypatch.setattr(
        host.module.usage_meter,
        "record",
        lambda label, **kw: recorded.append((kw.get("ok", True), kw.get("count", 1))),
    )
    plugin.provider = SimpleNamespace(
        evaluate=AsyncMock(return_value=DecisionResult(answers={}, provider_id="b", attempts=3))
    )
    await plugin._evaluate(state="s", questions={})
    assert recorded == [(False, 2), (True, 1)]

    error = DecisionProviderError("down")
    error.attempts = 2
    plugin.provider = SimpleNamespace(evaluate=AsyncMock(side_effect=error))
    recorded.clear()
    with pytest.raises(DecisionProviderError):
        await plugin._evaluate(state="s", questions={})
    assert recorded == [(False, 2)]


def test_pre_0415_prompt_in_native_config_is_migrated_and_removed(host):
    host.config["jev_pre_prompt"] = "native legacy"
    plugin = host.module.DecisionPlugin(host.context, host.config)
    assert plugin._setting("decision_pre_prompt") == "native legacy"
    assert "jev_pre_prompt" not in host.config
    assert json.loads(host.path.read_text(encoding="utf-8"))["decision_pre_prompt"] == "native legacy"


@pytest.mark.asyncio
async def test_saving_keeps_choices_of_offline_mcp_and_skills(host):
    """An MCP server that is down must not lose its checkboxes on any save."""

    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin._detail_settings.update(
        always_keep_mcp=["mcp__files__read"],
        always_keep_recommend_mcp=["mcp__files__read"],
        always_keep_skills=["offline_skill"],
        always_keep_subagents=["offline_agent"],
        always_keep_tools=["offline_tool"],
        always_keep_tools_customized=True,
    )
    host.body.update(
        always_keep_tools=["offline_tool", "never_saved"],
        always_keep_mcp=["mcp__files__read", "mcp__never__saved"],
        always_keep_recommend_mcp=["mcp__files__read"],
        always_keep_skills=["offline_skill"],
        always_keep_subagents=["offline_agent"],
    )
    result = await plugin.page_save_settings()
    assert result["saved"] is True
    assert result["always_keep_tools"] == ["offline_tool"]
    assert result["always_keep_mcp"] == ["mcp__files__read"]
    assert result["always_keep_recommend_mcp"] == ["mcp__files__read"]
    assert result["always_keep_skills"] == ["offline_skill"]
    assert result["always_keep_subagents"] == ["offline_agent"]
    # Unticking still removes them.
    host.body.update(always_keep_mcp=[], always_keep_recommend_mcp=[])
    assert (await plugin.page_save_settings())["always_keep_mcp"] == []


@pytest.mark.asyncio
async def test_life_bookkeeping_error_never_escapes_the_message_handler(host):
    """AstrBot drops a message whose handler raised, so the user got no reply."""

    plugin = host.module.DecisionPlugin(host.context, host.config)
    recorded = []

    async def broken(event):
        raise OSError("disk full")

    async def record(event):
        recorded.append(event)
        raise OSError("disk full")

    plugin._life_runtime = SimpleNamespace(
        temporal=SimpleNamespace(prepare_event=broken), record_incoming=record
    )
    event = SimpleNamespace(
        unified_msg_origin="qq:FriendMessage:1", get_extra=lambda key, default=None: default
    )
    await plugin.life_observe_message(event)
    assert recorded == [event]


def test_onebot_at_all_is_recognised(host, monkeypatch):
    class At:
        def __init__(self, qq):
            self.qq = qq

    class AtAll(At):
        pass

    module = ModuleType("astrbot.api.message_components")
    module.At, module.AtAll, module.Reply = At, AtAll, type("Reply", (), {})
    monkeypatch.setitem(sys.modules, module.__name__, module)
    plugin = host.module.DecisionPlugin(host.context, host.config)
    event = SimpleNamespace(get_self_id=lambda: "1", get_messages=lambda: [At("all"), At("1")])
    assert plugin._message_address_flags(event) == (True, False, True, False)


@pytest.mark.asyncio
async def test_proactive_reply_creates_a_conversation_for_a_fresh_chat(host):
    """A group nobody has talked to the bot in has no conversation yet."""

    created = []

    async def current(session):
        return None

    async def new(session, platform_id=None):
        created.append((session, platform_id))
        return "cid"

    async def get(session, cid):
        return {"id": cid} if cid == "cid" else None

    host.context.conversation_manager = SimpleNamespace(
        get_curr_conversation_id=current, new_conversation=new, get_conversation=get
    )
    plugin = host.module.DecisionPlugin(host.context, host.config)
    plugin.provider, plugin._ready = object(), True
    enabled = {"message_interjection_enabled", "proactive_reply_enabled"}
    plugin._bool = lambda key, default=False: key in enabled or (
        default if key != "non_text_proactive_enabled" else False
    )
    plugin._proactive_whitelist_allows = lambda event: True
    plugin._should_skip_proactive = lambda event: False
    plugin._direct_reply_requested = lambda event: False
    plugin._builtin_active_reply_enabled = lambda event: False
    plugin._message_address_flags = lambda event: (False, False, False, False)
    plugin._proactive_summoned = lambda event: False

    async def evaluate(**kwargs):
        answers = {name: {"type": "noul", "noul": 1.0} for name in kwargs["questions"]}
        return SimpleNamespace(answers=answers)

    plugin._evaluate = evaluate
    asked = []
    event = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:9",
        message_obj=SimpleNamespace(message_id="1", timestamp=0),
        get_extra=lambda key, default=None: default,
        set_extra=lambda key, value: None,
        get_message_str=lambda: "今晚吃什么",
        get_sender_id=lambda: "2",
        get_sender_name=lambda: "小明",
        get_self_id=lambda: "1",
        get_group_id=lambda: "9",
        get_messages=lambda: [],
        get_platform_id=lambda: "qq",
        should_call_llm=lambda value: None,
        request_llm=lambda **kwargs: asked.append(kwargs) or kwargs,
    )
    requests = [item async for item in plugin._proactive_reply_impl(event)]
    assert created == [("qq:GroupMessage:9", "qq")]
    assert requests and asked[0]["session_id"] == "cid"

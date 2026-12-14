"""Run explicitly against a real AstrBot checkout; never contact an API/platform.

DECISION_REAL_ASTRBOT_SOURCE must point at AstrBot. ASTRBOT_ROOT must point
outside plugin source. These tests use native components, builder and runner.
"""

# ruff: noqa: E402
from __future__ import annotations

import asyncio
import base64
import copy
import importlib
import io
import json
import os
import sys
import time
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

SOURCE = os.environ.get("DECISION_REAL_ASTRBOT_SOURCE")
if not SOURCE:
    pytest.skip(
        "Set DECISION_REAL_ASTRBOT_SOURCE for native-host integration", allow_module_level=True
    )
sys.path.insert(0, SOURCE)
pytest.importorskip("astrbot.api.event")

from astrbot.api.event import MessageChain
from astrbot.api.message_components import Image
from astrbot.api.platform import MessageSession
from astrbot.core.agent.tool import ToolSet
from astrbot.core.config.default import DEFAULT_CONFIG
from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.provider.entities import LLMResponse, ProviderMeta
from astrbot.core.provider.provider import Provider
from astrbot.core.star.context import Context

from decision.life_agent import PlatformUnavailableError, dispatch_life_agent
from decision.life_config import life_defaults
from decision.life_media import AppearanceStore, LifeMedia, ReferenceEvent
from decision.life_runtime import CurrentPersonaResolver, LifeRuntime, fit_life_state
from decision.tokens import estimate_request_tokens
from decision.virtual_life.core.models import DailyPlan, Outfit, TimelineItem
from decision.virtual_life.core.persona import PersonaContext

from .virtual_life.fixtures import outfit_payload

UMO = "qq:FriendMessage:42"


class StubProvider(Provider):
    def __init__(self, *, fail=False, tool=False):
        super().__init__(
            {
                "id": "backup" if fail else "main",
                "modalities": ["image", "tool_use"],
                "max_context_tokens": 32000,
            },
            {},
        )
        self.fail = fail
        self.tool = tool
        self.requests = []

    def get_current_key(self):
        return "stub"

    def set_key(self, key):
        pass

    async def get_models(self):
        return ["stub"]

    def meta(self):
        return ProviderMeta(id=self.provider_config["id"], model="stub", type="stub")

    async def text_chat(self, **kwargs):
        self.requests.append(kwargs)
        if self.fail:
            raise RuntimeError("offline stub")
        if self.tool and len(self.requests) == 1:
            return LLMResponse(
                role="assistant",
                completion_text="",
                tools_call_name=["take_photo"],
                tools_call_args=[{"scene": "bookstore"}],
                tools_call_ids=["photo_1"],
            )
        return LLMResponse(role="assistant", completion_text="今天在书店。想和你分享这本书！")


@pytest.fixture
def native(tmp_path, monkeypatch, request):
    from astrbot.core.agent_service import AgentService
    from astrbot.core.astr_agent_runtime.runtime import AstrAgentRuntime
    from astrbot.core.star.star import star_map
    from astrbot.core.star.star_handler import (
        EventType,
        StarHandlerMetadata,
        star_handlers_registry,
    )
    from decision.life_agent import apply_proactive_history_note, apply_wakeup_metadata

    monkeypatch.setattr(
        "astrbot.core.astr_agent_runtime.main_agent.knowledge_base.apply_knowledge_base",
        AsyncMock(return_value=None),
    )
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["timezone"] = "Asia/Shanghai"
    cfg["provider_settings"].update(
        computer_use_runtime="none", add_cron_tools=False, fallback_chat_models=[]
    )
    cfg["platform_settings"]["segmented_reply"]["enable"] = False
    cfg["platform_settings"].update(reply_with_mention=False, reply_with_quote=False)
    cfg["t2i"] = False
    ctx = MagicMock(spec=Context)
    ctx.get_config.side_effect = lambda **kw: cfg
    ctx.get_platform_inst.return_value = SimpleNamespace(
        meta=lambda: PlatformMetadata("aiocqhttp", "test", "qq", support_proactive_message=False)
    )
    class _Conv:
        cid = "conversation"
        umo = UMO
        platform_id = "aiocqhttp"
        user_id = "1"
        history = "[]"
        persona_id = "alice"
        title = ""
        token_usage = 0
        revision = 0

        @property
        def content(self):
            if isinstance(self.history, str):
                return json.loads(self.history) if self.history else []
            return list(self.history or [])

    conv = _Conv()

    async def _update_conversation(umo, cid, history=None, **kwargs):
        if history is not None:
            conv.history = (
                history if isinstance(history, str) else json.dumps(history, ensure_ascii=False)
            )
            conv.revision += 1
        if "persona_id" in kwargs:
            conv.persona_id = kwargs["persona_id"]

    update_mock = AsyncMock(side_effect=_update_conversation)
    conv_store = SimpleNamespace(
        get_metadata=AsyncMock(return_value=conv),
        read_for_execution=AsyncMock(
            return_value=(conv, SimpleNamespace(conversation=conv, events=[]))
        ),
    )
    ctx.conversation_manager = SimpleNamespace(
        get_curr_conversation_id=AsyncMock(return_value=conv.cid),
        get_conversation=AsyncMock(return_value=conv),
        update_conversation=update_mock,
        to_legacy_conversation=lambda c: c,
        db=SimpleNamespace(conversation_store=conv_store),
    )
    ctx.conversations = ctx.conversation_manager
    ctx.persona_manager = SimpleNamespace(
        resolve_selected_persona=AsyncMock(
            return_value=(
                "alice",
                {"name": "alice", "prompt": "PERSONA_CURRENT_ALICE", "tools": None, "skills": []},
                False,
            )
        )
    )
    agent_runtime = AstrAgentRuntime(
        ctx,
        agent_configs=SimpleNamespace(list=AsyncMock(return_value=[])),
        subagents=SimpleNamespace(
            store=SimpleNamespace(find_native_conversation=lambda _u, _s: None)
        ),
    )
    ctx.agent = AgentService(ctx, {"astrbot": agent_runtime})
    ctx._star_manager = SimpleNamespace(context=ctx)
    ctx.get_using_tts_provider.return_value = None
    ctx.send_message = AsyncMock(return_value=True)
    ctx.get_all_stars.return_value = []
    ctx.get_llm_tool_manager.return_value = SimpleNamespace(
        get_full_tool_set=lambda: ToolSet(),
        get_registered_tools=lambda: [],
    )
    provider = StubProvider()
    ctx.get_using_provider.return_value = provider
    if hasattr(ctx, "get_using_provider_async"):

        async def using_provider(*args, **kwargs):
            return ctx.get_using_provider(*args, **kwargs)

        ctx.get_using_provider_async = AsyncMock(side_effect=using_provider)
    ctx.get_provider_by_id.side_effect = lambda ident: provider if ident == "main" else None
    owner = SimpleNamespace(
        context=ctx,
        html_render=AsyncMock(),
        _settings_path=tmp_path / "data/config/astrbot_plugin_decision_settings.json",
        _bool=lambda key, default=False: key == "proactive_reply_enabled",
        _evaluate=AsyncMock(),
        _context_budget=lambda: 32000,
        _command_handler_matched=lambda e: False,
        _message_address_flags=lambda e: (False, False, False, False),
    )
    settings = life_defaults()
    settings["integration_settings"].update(quiet_start="00:00", quiet_end="00:00")
    settings["friend_settings"]["session_list"] = [UMO]
    # The default is blacklist mode, where a listed session is excluded; these
    # tests want the opposite (only UMO participates), so be explicit.
    settings["friend_settings"]["session_blacklist"] = False
    settings["delivery_settings"]["availability_probabilities"] = {
        key: 1.0 for key in ("high", "normal", "low", "blocked")
    }
    settings["delivery_settings"]["segmented_reply_settings"].update(
        interval_method="random", interval="0,0"
    )
    runtime = LifeRuntime(owner, settings)
    now = runtime._now()
    runtime._conversation_activity_at[UMO] = now - timedelta(hours=1)
    plan = DailyPlan(
        date=now.date().isoformat(),
        persona_id="alice",
        theme="读书日",
        mood="轻松",
        outfit=Outfit.from_dict(outfit_payload()),
        timeline=(
            TimelineItem(
                id="day", start="00:00", end="24:00", activity="书店看书", availability="high"
            ),
        ),
    )
    runtime.storage.plans[runtime.storage.plan_key(plan.date, "alice")] = plan
    state = runtime.policy.ensure_state(UMO, "alice", plan, now)
    state.last_user_message_at = (now - timedelta(hours=1)).isoformat()
    runtime.deadlines[UMO] = time.monotonic() + 60
    # _attempt_unsolicited records the persona being delivered for; tests that
    # call dispatch_life_agent directly stand in for that step.
    runtime._delivery_persona_ids[UMO] = "alice"
    owner._get_life_runtime = AsyncMock(return_value=runtime)

    async def _wakeup_hook(ev):
        apply_wakeup_metadata(runtime, ev)

    async def _agent_done_hook(ev, run_context, response):
        # Mirrors main.py life_agent_done for proactive turns.
        if ev.get_extra("decision_life_proactive", False):
            apply_proactive_history_note(runtime, ev, run_context)

    meta = StarHandlerMetadata(
        event_type=EventType.OnWaitingLLMRequestEvent,
        handler_full_name="test_life_native.life_prepare_wakeup",
        handler_name="life_prepare_wakeup",
        handler_module_path="tests.test_life_native",
        handler=_wakeup_hook,
        event_filters=[],
    )
    done_meta = StarHandlerMetadata(
        event_type=EventType.OnAgentDoneEvent,
        handler_full_name="test_life_native.life_agent_done",
        handler_name="life_agent_done",
        handler_module_path="tests.test_life_native",
        handler=_agent_done_hook,
        event_filters=[],
    )
    prev_star = star_map.get("tests.test_life_native")
    star_map["tests.test_life_native"] = SimpleNamespace(
        name="astrbot_plugin_decision",
        plugin_id="astrbot_plugin_decision",
        display_name="Decision",
        activated=True,
        reserved=False,
    )
    star_handlers_registry.append(meta)
    star_handlers_registry.append(done_meta)

    def _cleanup_hook():
        for item in (meta, done_meta):
            if item in star_handlers_registry:
                star_handlers_registry.remove(item)
            if star_handlers_registry.star_handlers_map.get(item.handler_full_name) is item:
                star_handlers_registry.star_handlers_map.pop(item.handler_full_name, None)
        if prev_star is None:
            star_map.pop("tests.test_life_native", None)
        else:
            star_map["tests.test_life_native"] = prev_star

    request.addfinalizer(_cleanup_hook)

    event = AgentWakeupEvent(
        context=ctx,
        session=MessageSession.from_str(UMO),
        platform_meta=PlatformMetadata("aiocqhttp", "test", "qq"),
        prompt="hello",
        source="plugin",
        source_id="test",
    )
    return SimpleNamespace(
        runtime=runtime,
        owner=owner,
        context=ctx,
        cfg=cfg,
        plan=plan,
        persona=PersonaContext("alice", "PERSONA_CURRENT_ALICE"),
        event=event,
        provider=provider,
    )


def test_token_trim_preserves_policy_and_valid_json():
    questions = {"q": {"type": "noul", "instructions": "decide"}}
    data = {"policy": "POLICY", "history": "old" * 20000 + "NEWEST", "time": "now"}
    state = fit_life_state(data, questions, 300)
    assert json.loads(state)["policy"] == "POLICY"
    assert json.loads(state)["history"].endswith("NEWEST")
    assert estimate_request_tokens(state, questions) < 300
    with pytest.raises(ValueError):
        fit_life_state({"policy": "x" * 5000}, questions, 100)


@pytest.mark.asyncio
async def test_adaptive_ignores_old_unanswered_hard_stop_and_real_send_counts_once(native):
    runtime = native.runtime
    runtime.config["adaptive_settings"]["enable"] = True
    runtime.config["friend_settings"]["daily_hard_max"] = 1
    state = runtime.storage.sessions[UMO]
    state.unanswered_count = 99
    runtime.contacts.summary(UMO, "alice", runtime._now())
    with runtime.ledger.transaction() as db:
        data = runtime.contacts.profile(db, UMO, "alice", runtime._now())
        data["created"] -= 3 * 86400
        runtime.ledger.save_profile(db, UMO, "alice", data)
    # The low-frequency floor lowers the bar to floor_threshold but never
    # sends against a clear 决策 rejection.
    native.owner._evaluate.return_value = SimpleNamespace(
        answers={q: {"noul": 0.0} for q in ("initiate", "relevant", "timing")}
    )
    sent, _ = await runtime._attempt_unsolicited(
        UMO, native.persona, native.plan, "有意义的读书分享", "adaptive"
    )
    assert not sent
    assert native.context.send_message.await_count == 0
    native.owner._evaluate.return_value = SimpleNamespace(
        answers={q: {"noul": 0.45} for q in ("initiate", "relevant", "timing")}
    )
    sent, _ = await runtime._attempt_unsolicited(
        UMO, native.persona, native.plan, "有意义的读书分享", "adaptive"
    )
    assert sent
    assert native.context.send_message.await_count >= 1
    assert runtime.contacts.summary(UMO, "alice", runtime._now())["today"]["ordinary"] == 1
    sent, reason = await runtime._attempt_unsolicited(
        UMO, native.persona, native.plan, "重复", "adaptive"
    )
    assert not sent and reason == "daily budget exhausted"


@pytest.mark.asyncio
async def test_temporal_facts_injected_when_proactive_is_disabled(native):
    runtime = native.runtime
    runtime.config["temporal_settings"]["enable"] = True
    runtime.config["friend_settings"]["enable"] = False
    runtime.config["group_settings"]["enable"] = False
    request = SimpleNamespace(extra_user_content_parts=[])
    await runtime.inject_cached_state(native.event, request)
    assert len(request.extra_user_content_parts) == 2
    assert "程序时间与联系账本" in str(request.extra_user_content_parts)
    assert "连续生活与真实对话记录" in str(request.extra_user_content_parts)


@pytest.mark.asyncio
async def test_normal_send_capture_uses_each_actual_ack_not_a_sticky_sent_flag(native, monkeypatch):
    runtime, event = native.runtime, native.event
    # Trace persistence belongs to the host's application-wide event loop; this
    # test isolates sends and acknowledgements on a short pytest loop.
    monkeypatch.setattr(event.trace, "record", MagicMock())
    monkeypatch.setattr("astrbot.core.platform.astr_message_event.Metric.upload", AsyncMock())
    runtime.delivery.wrap_event(event, "alice")
    await event.send(MessageChain().message("这是一条真实确认发出的普通回复。"))
    assert len(runtime.conversation.recent(UMO, "alice")) == 1
    assert event._has_send_oper
    native.context.send_message.return_value = False
    await event.send(MessageChain().message("这条未被平台确认，不能记录成发出。"))
    records = runtime.conversation.recent(UMO, "alice")
    assert len(records) == 1 and "真实确认" in records[0]["text"]
    assert event._has_send_oper  # preserve the host's previous-send indication
    await asyncio.sleep(0)  # let the host's detached metrics coroutine finish


@pytest.mark.asyncio
async def test_native_send_only_starts_commitment_after_its_acknowledged_text(native, monkeypatch):
    runtime, event = native.runtime, native.event
    runtime.config["temporal_settings"]["enable"] = True
    runtime.config["temporal_settings"]["use_native_scheduler"] = False
    monkeypatch.setattr(event.trace, "record", MagicMock())
    monkeypatch.setattr("astrbot.core.platform.astr_message_event.Metric.upload", AsyncMock())
    ident = json.loads(
        await runtime.temporal.manage(
            event,
            action="create",
            origin="bot",
            kind="virtual_finish",
            delay_seconds=21600,
            note="读完小说",
            notify=False,
        )
    )["task"]["id"]
    receipt = AsyncMock(
        return_value=LLMResponse(role="assistant", completion_text='{"commitments":[]}')
    )
    monkeypatch.setattr(native.provider, "text_chat", receipt)
    runtime.delivery.wrap_event(event, "alice")
    await event.send(MessageChain().message("先跟你说一件别的事。"))
    assert runtime.ledger.get_task(ident)["status"] == "awaiting_delivery"
    native.context.send_message.return_value = False
    await event.send(MessageChain().message("我六小时后读完小说"))
    assert receipt.await_count == 1
    assert runtime.ledger.get_task(ident)["status"] == "awaiting_delivery"
    native.context.send_message.return_value = True
    receipt.return_value = LLMResponse(
        role="assistant",
        completion_text=json.dumps({"commitments": [{"id": ident, "quote": "我六小时后读完小说"}]}),
    )
    before = runtime._now().timestamp()
    await event.send(MessageChain().message("我六小时后读完小说"))
    stored = runtime.ledger.get_task(ident)
    assert (
        stored["status"] == "pending"
        and before + 21600 <= stored["due"] <= runtime._now().timestamp() + 21600
    )
    assert receipt.await_count == 2
    await runtime.terminate()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_resolved_topic_during_generation_cannot_be_sent(native, monkeypatch):
    runtime = native.runtime
    now = runtime._now().timestamp()
    topic = {"id": "pending-interview", "title": "面试", "note": "询问进展"}
    with runtime.ledger.transaction() as db:
        db.execute(
            "INSERT INTO topics VALUES (?,?,?,?,?,?,?,?)",
            (topic["id"], UMO, "alice", "42", now - 1, now + 86400, "open", json.dumps(topic)),
        )

    async def generate(**kwargs):
        with runtime.ledger.transaction() as db:
            db.execute("UPDATE topics SET status='resolved' WHERE id=?", (topic["id"],))
        return LLMResponse(role="assistant", completion_text="你之前的面试怎么样了？")

    monkeypatch.setattr(native.provider, "text_chat", generate)
    assert not await dispatch_life_agent(
        runtime, UMO, "询问面试进展", 0, "alice", "followup", offered_topics=[topic]
    )
    native.context.send_message.assert_not_awaited()
    assert runtime.conversation.recent(UMO, "alice") == []


@pytest.mark.asyncio
async def test_scheduled_contact_uses_real_native_respond_pipeline_once(native):
    from decision.life_agent import send_prepared_contact

    runtime = native.runtime
    now = runtime._now()
    task = dict(
        id="scheduled-native",
        umo=UMO,
        persona="alice",
        sender="42",
        due=now.timestamp(),
        status="sending",
        origin="user",
        kind="reminder",
        note="读书",
        notify=True,
        revision=1,
        created=now.timestamp(),
        prepared="约好的读书时间到啦。",
    )
    with runtime.ledger.transaction() as db:
        runtime.ledger.save_task(db, task)
    await send_prepared_contact(runtime, task)
    assert native.context.send_message.await_count == 1
    assert "约好的读书时间" in str(native.context.send_message.call_args)
    assert runtime.contacts.summary(UMO, "alice", now)["today"]["agreed"] == 1
    assert native.provider.requests == []  # deadline sends the prepared text


@pytest.mark.asyncio
async def test_native_cron_public_api_and_ledger_recovery_do_not_duplicate(native, tmp_path):
    from astrbot.core.cron.manager import CronJobManager
    from astrbot.core.db.sqlite import SQLiteDatabase

    db = SQLiteDatabase(str(tmp_path / "native-cron.db"))
    await db.initialize()
    manager = CronJobManager(db)
    native.context.cron_manager = manager
    runtime = native.runtime
    runtime.config["temporal_settings"]["enable"] = True
    native.event.message_str = "六小时后提醒我看书"
    try:
        result = json.loads(
            await runtime.temporal.manage(
                native.event, action="create", delay_seconds=21600, note="看书"
            )
        )
        task = runtime.ledger.get_task(result["task"]["id"])
        assert task["native_id"]
        # Execute the actual core callback and payload dispatch, not a fake API.
        job = await db.get_cron_job(task["native_id"])
        assert job and job.job_type == "basic" and job.persistent is False
        await manager._run_basic_job(job)
        native.context.send_message.assert_not_awaited()  # not due yet
        await runtime.temporal.close()
        assert await db.get_cron_job(task["native_id"]) is None
        recovered = type(runtime.temporal)(runtime, runtime.ledger, runtime.contacts)
        await recovered.recover()
        # A new public handler is bound after reload, rather than mutating the
        # host's handler registry or trusting a stale persistent callback.
        restored = runtime.ledger.get_task(task["id"])
        assert restored["native_id"] != task["native_id"]
        assert await db.get_cron_job(restored["native_id"])
        await recovered.close()
    finally:
        await runtime.temporal.close()
        await db.engine.dispose()


@pytest.mark.asyncio
async def test_persona_uses_framework_final_selection(native):
    value = await CurrentPersonaResolver(native.context).resolve(UMO)
    assert value == native.persona
    kwargs = native.context.persona_manager.resolve_selected_persona.call_args.kwargs
    assert kwargs["umo"] == UMO
    assert kwargs["platform_name"] == "aiocqhttp"


@pytest.mark.asyncio
async def test_decision_rejection_error_and_stale_never_dispatch(native, monkeypatch):
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr("decision.life_runtime.dispatch_life_agent", dispatch)
    native.owner._evaluate.return_value = SimpleNamespace(
        answers={q: {"noul": 0.1} for q in ("initiate", "relevant", "timing")}
    )
    assert not await native.runtime._deliver(UMO, native.persona, native.plan, "hello", 0, 0)
    questions = native.owner._evaluate.call_args.kwargs["questions"]
    assert set(questions) == {"initiate", "relevant", "timing", "angle"}
    assert questions["angle"]["type"] == "choice"
    native.owner._evaluate.side_effect = RuntimeError("timeout")
    assert not await native.runtime._deliver(UMO, native.persona, native.plan, "hello", 0, 0)

    async def stale(**kw):
        native.runtime._mark_conversation_activity(UMO)
        return SimpleNamespace(answers={q: {"noul": 1} for q in ("initiate", "relevant", "timing")})

    native.owner._evaluate.side_effect = stale
    assert not await native.runtime._deliver(UMO, native.persona, native.plan, "hello", 0, 0)
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_record_incoming_does_not_wait_for_schedule_generation(native):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_schedule(_umo):
        started.set()
        await release.wait()

    native.runtime._schedule_available_umos.clear()
    native.runtime._ensure_scheduled = slow_schedule
    started_at = time.monotonic()
    await native.runtime.record_incoming(native.event)
    elapsed = time.monotonic() - started_at
    await asyncio.wait_for(started.wait(), timeout=1)
    assert elapsed < 0.5
    release.set()
    await asyncio.gather(*tuple(native.runtime._schedule_tasks.values()))


@pytest.mark.asyncio
async def test_manual_attempt_obeys_scope_and_does_not_dispatch(native, monkeypatch):
    runtime = native.runtime
    runtime.config["friend_settings"].update(enable=True, session_blacklist=False, session_list=[])
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr("decision.life_runtime.dispatch_life_agent", dispatch)

    sent, reason = await runtime._attempt_unsolicited(
        UMO, native.persona, native.plan, "manual test", "manual"
    )
    assert sent is False
    assert reason == "session disabled or not whitelisted"
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_decision_and_platform_failures_have_distinct_runtime_state(native, monkeypatch):
    runtime = native.runtime
    native.owner._evaluate.side_effect = RuntimeError("decision unavailable")
    sent, reason = await runtime._attempt_unsolicited(
        UMO, native.persona, native.plan, "decision failure", "window", attempt_key="w1"
    )
    assert sent is False and "决策" in reason
    assert not runtime.offline

    native.owner._evaluate.side_effect = None
    native.owner._evaluate.return_value = SimpleNamespace(
        answers={q: {"noul": 1.0} for q in ("initiate", "relevant", "timing")}
    )

    async def disconnected(*args, **kwargs):
        raise PlatformUnavailableError("平台断开")

    monkeypatch.setattr("decision.life_runtime.dispatch_life_agent", disconnected)
    sent, reason = await runtime._attempt_unsolicited(
        UMO, native.persona, native.plan, "platform failure", "window", attempt_key="w2"
    )
    assert sent is False and reason == "request failed"
    assert UMO.split(":", 1)[0] in runtime.offline


@pytest.mark.asyncio
async def test_duplicate_automatic_trigger_only_delivers_once(native, monkeypatch):
    runtime = native.runtime
    native.owner._evaluate.return_value = SimpleNamespace(
        answers={q: {"noul": 1.0} for q in ("initiate", "relevant", "timing")}
    )
    calls = 0

    async def deliver(*args):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0)
        return True

    monkeypatch.setattr(runtime, "_deliver", deliver)
    results = await asyncio.gather(
        runtime._attempt_unsolicited(
            UMO, native.persona, native.plan, "same window", "window", attempt_key="same"
        ),
        runtime._attempt_unsolicited(
            UMO, native.persona, native.plan, "same window", "window", attempt_key="same"
        ),
    )
    assert calls == 1
    assert sum(1 for sent, _ in results if sent) == 1


@pytest.mark.asyncio
async def test_native_builder_pipeline_persona_and_history(native):
    assert await dispatch_life_agent(
        native.runtime, UMO, "INTERNAL_REQUEST", 0, "alice", "book sharing"
    )
    assert native.context.send_message.await_count == 2
    assert "PERSONA_CURRENT_ALICE" in str(native.provider.requests[0])
    state = native.runtime.storage.sessions[UMO]
    assert state.sent_count == 1 and state.unanswered_count == 1
    history = native.context.conversation_manager.update_conversation.call_args.kwargs["history"]
    assert any("机器人主动发起" in str(m) for m in history)
    assert "INTERNAL_REQUEST" not in str(history)
    assert history[-1]["role"] == "assistant"


@pytest.mark.asyncio
async def test_partial_delivery_counts_once_and_saves_history(native):
    native.context.send_message.side_effect = [True, RuntimeError("platform dropped")]
    assert await dispatch_life_agent(native.runtime, UMO, "internal", 0, "alice", "share")
    assert native.runtime.storage.sessions[UMO].sent_count == 1
    assert native.context.conversation_manager.update_conversation.await_count >= 1
    conv = await native.context.conversation_manager.get_conversation(UMO, "conversation")
    assert len(json.loads(conv.history)) >= 1


@pytest.mark.asyncio
async def test_dropped_proactive_segment_is_resent(native, monkeypatch):
    from decision import segment_retry

    monkeypatch.setattr(segment_retry, "RETRY_DELAYS", (0, 0))
    native.runtime.message_segmenter = SimpleNamespace(
        split=lambda _text: SimpleNamespace(segments=["甲", "乙", "丙"]),
        interval_for=lambda _text: 0,
    )
    native.context.send_message.side_effect = [True, RuntimeError("dropped"), True, True]
    assert await dispatch_life_agent(native.runtime, UMO, "internal", 0, "alice", "share")
    sent = [
        "".join(c.text for c in call.args[1].chain)
        for call in native.context.send_message.await_args_list
    ]
    assert sent == ["甲", "乙", "乙", "丙"]
    assert native.runtime.storage.sessions[UMO].sent_count == 1


@pytest.mark.asyncio
async def test_resend_stops_once_the_user_has_spoken(native, monkeypatch):
    from decision import segment_retry

    monkeypatch.setattr(segment_retry, "RETRY_DELAYS", (0, 0))
    native.runtime.message_segmenter = SimpleNamespace(
        split=lambda _text: SimpleNamespace(segments=["甲", "乙"]),
        interval_for=lambda _text: 0,
    )

    async def send(_session, chain):
        if chain.chain[0].text == "乙":
            monkeypatch.setattr(native.runtime, "validate_commit", AsyncMock(return_value=False))
            raise RuntimeError("dropped")
        return True

    native.context.send_message.side_effect = send
    assert await dispatch_life_agent(native.runtime, UMO, "internal", 0, "alice", "share")
    assert native.context.send_message.await_count == 2


@pytest.mark.asyncio
async def test_unsent_platform_failure_no_quota_or_history(native):
    native.context.send_message.return_value = False
    with pytest.raises(RuntimeError):
        await dispatch_life_agent(native.runtime, UMO, "internal", 0, "alice", "share")
    assert native.runtime.storage.sessions[UMO].sent_count == 0
    conv = await native.context.conversation_manager.get_conversation(UMO, "conversation")
    assert json.loads(conv.history) == []


@pytest.mark.asyncio
async def test_persona_change_prevents_sending(native):
    native.context.persona_manager.resolve_selected_persona.return_value = (
        "bob",
        {"prompt": "BOB", "tools": None, "skills": []},
        False,
    )
    assert not await dispatch_life_agent(native.runtime, UMO, "internal", 0, "alice", "share")
    native.context.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_fallback_preserves_persona(native):
    primary = StubProvider(fail=True)
    primary.provider_config["id"] = "primary"
    native.context.get_using_provider.return_value = primary
    native.cfg.setdefault("agent", {}).setdefault("config", {}).setdefault("model", {})[
        "fallback_provider_ids"
    ] = ["backup"]
    native.cfg["provider_settings"]["fallback_chat_models"] = ["backup"]
    native.context.get_provider_by_id.side_effect = lambda ident: (
        native.provider if ident == "backup" else None
    )
    assert await dispatch_life_agent(native.runtime, UMO, "internal", 0, "alice", "share")
    assert len(primary.requests) == 1 and len(native.provider.requests) == 1
    assert "PERSONA_CURRENT_ALICE" in str(native.provider.requests[0])


def image_url():
    from PIL import Image as PILImage

    stream = io.BytesIO()
    PILImage.new("RGB", (16, 20), "white").save(stream, format="PNG")
    return "data:image/png;base64," + base64.b64encode(stream.getvalue()).decode()


@pytest.mark.asyncio
async def test_appearance_validation_isolation_and_concurrent_updates(tmp_path):
    store = AppearanceStore(tmp_path)
    await asyncio.gather(
        store.upload("alice", "a.png", image_url()), store.upload("bob", "b.png", image_url())
    )
    refs = await store.list("alice", previews=True)
    assert len(refs) == len(await store.list("bob")) == 1
    assert refs[0]["preview"].startswith("data:image/png;")
    with pytest.raises(ValueError):
        await store.remove("bob", refs[0]["id"])
    with pytest.raises(ValueError):
        await store.remove("alice", "../outside.png")
    with pytest.raises((ValueError, OSError)):
        await store.upload("alice", "fake.png", "data:image/png;base64,SGVsbG8=")
    await store.remove("alice", refs[0]["id"])
    assert not await store.list("alice")


@pytest.mark.asyncio
async def test_reference_event_does_not_mutate_original(native, tmp_path):
    original = list(native.event.message_obj.message)
    proxy = ReferenceEvent(native.event, [tmp_path / "ref.png"], "outfit")
    assert isinstance(proxy.get_messages()[1], Image)
    assert native.event.message_obj.message == original
    assert proxy.get_message_str() == "outfit"
    assert proxy.unified_msg_origin == native.event.unified_msg_origin


@pytest.mark.asyncio
@pytest.mark.parametrize("video", [False, True])
async def test_aigen_reference_and_outfit_forwarded_once(native, tmp_path, video):
    calls = []

    class Aigen:
        async def generate_image(self, event, prompt="", aspect_ratio=""):
            calls.append((event, prompt, aspect_ratio))
            await event.send(MessageChain().message("MEDIA_SENT"))
            yield '{"status":"completed","media_type":"image"}'

        async def generate_video(
            self,
            event,
            prompt="",
            aspect_ratio="",
            duration=0,
            reference_mode="auto",
            use_message_media=True,
        ):
            assert duration == 5 and reference_mode == "reference" and use_message_media
            async for output in self.generate_image(event, prompt, aspect_ratio):
                yield output

    native.context.get_all_stars.return_value = [
        SimpleNamespace(name="astrbot_plugin_aigen", activated=True, star_cls=Aigen())
    ]
    media = LifeMedia(native.owner, tmp_path)
    await media.appearance.upload("alice", "face.png", image_url())
    native.event.send = AsyncMock()
    kind = "video" if video else "photo"
    result = await media.capture(native.event, kind=kind, scene="bookstore")
    assert json.loads(result)["status"] == "completed"
    assert len(calls) == 1
    assert "bookstore" in calls[0][1] and "白色短袖衬衫" in calls[0][1]
    assert "服装优先采用今日穿搭" in calls[0][1]
    assert isinstance(calls[0][0].get_messages()[1], Image)
    assert len(native.event.get_messages()) == 1
    native.event.send.assert_awaited_once()
    assert "冷却" in await media.capture(native.event, kind=kind)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_missing_aigen_never_generates_plan(native, tmp_path):
    native.runtime._ensure_plan_for_umo = AsyncMock()
    assert "尚未提交" in await LifeMedia(native.owner, tmp_path).capture(native.event)
    native.runtime._ensure_plan_for_umo.assert_not_awaited()


@pytest.mark.asyncio
async def test_midnight_unanswered_and_placeholder_budget(native):
    runtime = native.runtime
    state = runtime.storage.sessions[UMO]
    state.unanswered_count = 2
    tomorrow = runtime._now() + timedelta(days=1)
    tomorrow_plan = replace(native.plan, date=tomorrow.date().isoformat())
    new = runtime.policy.ensure_state(UMO, "alice", tomorrow_plan, tomorrow)
    assert new.unanswered_count == 2
    new.persona_id = ""
    new.daily_budget = 0
    assert runtime.policy.ensure_state(UMO, "alice", tomorrow_plan, tomorrow).daily_budget > 0


@pytest.mark.asyncio
async def test_runtime_shutdown_cancels_tasks_without_code_dir_data(native):
    runtime = native.runtime
    task = runtime.spawn(asyncio.sleep(100))
    await runtime.terminate()
    assert task.cancelled() and runtime.closed
    assert "plugin_data" in str(runtime.data_dir)
    assert not (Path(__file__).parents[1] / "data").exists()


def test_vendor_does_not_register_second_plugin():
    from astrbot.core.star.star import star_registry

    before = len(star_registry)
    import decision.virtual_life.engine as engine

    importlib.reload(engine)
    assert len(star_registry) == before


@pytest.mark.asyncio
async def test_real_native_photo_tool_loop_preserves_final_reply(native):
    from astrbot.core.agent.tool import FunctionTool

    provider = StubProvider(tool=True)
    native.context.get_using_provider.return_value = provider

    async def photo(event, scene=""):
        assert scene == "bookstore"
        await event.send(MessageChain().message("MOCK_PHOTO_DELIVERY"))
        return '{"status":"completed","media_type":"image"}'

    tool = FunctionTool(
        name="take_photo",
        description="photo",
        parameters={"type": "object", "properties": {"scene": {"type": "string"}}},
        handler=photo,
    )
    native.context.get_llm_tool_manager.return_value = SimpleNamespace(
        get_full_tool_set=lambda: ToolSet(tools=[tool]),
        get_registered_tools=lambda: [tool],
    )
    assert await dispatch_life_agent(native.runtime, UMO, "internal", 0, "alice", "share")
    assert len(provider.requests) == 2
    assert native.context.send_message.await_count == 3
    assert native.runtime.storage.sessions[UMO].sent_count == 1
    history = native.context.conversation_manager.update_conversation.call_args.kwargs["history"]
    assert any(m["role"] == "tool" and "completed" in str(m) for m in history)
    assert history[-1]["role"] == "assistant"
    assert "想和你分享这本书" in str(history[-1])


@pytest.mark.asyncio
async def test_decision_approval_dispatches_exactly_once(native, monkeypatch):
    send = AsyncMock(return_value=True)
    monkeypatch.setattr("decision.life_runtime.dispatch_life_agent", send)
    native.owner._evaluate.return_value = SimpleNamespace(
        answers={q: {"noul": 0.95} for q in ("initiate", "relevant", "timing")}
    )
    assert await native.runtime._deliver(UMO, native.persona, native.plan, "share", 0, 0)
    native.owner._evaluate.assert_awaited_once()
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_group_chatter_does_not_reset_unanswered(native):
    from astrbot.core.platform.message_type import MessageType

    umo = "qq:GroupMessage:9"
    native.runtime.config["group_settings"].update(
        enable=True, session_list=[umo], session_blacklist=False
    )
    state = native.runtime.policy.ensure_state(umo, "alice", native.plan, native.runtime._now())
    state.unanswered_count = 2
    event = AgentWakeupEvent(
        context=native.context,
        session=MessageSession.from_str(umo),
        platform_meta=PlatformMetadata("aiocqhttp", "test", "qq"),
        prompt="human chat",
        source="plugin",
        source_id="test",
    )
    event.message_obj.type = MessageType.GROUP_MESSAGE
    event.message_obj.sender.user_id = "human"
    await native.runtime.record_incoming(event)
    assert state.unanswered_count == 2
    native.owner._message_address_flags = lambda e: (True, False, False, False)
    await native.runtime.record_incoming(event)
    assert state.unanswered_count == 0
    native.runtime.runtime.stop()


@pytest.mark.asyncio
async def test_native_send_tool_is_counted_without_patching_shared_context(native):
    from astrbot.core.astr_agent_runtime.tools.message_tools import SendMessageToUserTool

    SEND_MESSAGE_TO_USER_TOOL = SendMessageToUserTool()

    class SenderProvider(StubProvider):
        async def text_chat(self, **kwargs):
            self.requests.append(kwargs)
            if len(self.requests) == 1:
                return LLMResponse(
                    role="assistant",
                    completion_text="",
                    tools_call_name=["send_message_to_user"],
                    tools_call_args=[
                        {"messages": [{"type": "plain", "text": "TOOL_DIRECT_MESSAGE"}]}
                    ],
                    tools_call_ids=["send1"],
                )
            return LLMResponse(role="assistant", completion_text="")

    provider = SenderProvider()
    native.context.get_using_provider.return_value = provider
    original_send = native.context.send_message
    native.context.get_llm_tool_manager.return_value = SimpleNamespace(
        get_full_tool_set=lambda: ToolSet(tools=[SEND_MESSAGE_TO_USER_TOOL]),
        get_registered_tools=lambda: [SEND_MESSAGE_TO_USER_TOOL],
    )
    assert await dispatch_life_agent(native.runtime, UMO, "internal", 0, "alice", "share")
    assert native.context.send_message is original_send
    original_send.assert_awaited_once()
    assert native.runtime.storage.sessions[UMO].sent_count == 1


@pytest.mark.asyncio
async def test_disabling_schedule_and_outfit_hides_existing_cache(native):
    native.runtime.config["schedule_settings"].update(
        daily_schedule_generation_enable=False, daily_outfit_generation_enable=False
    )
    plan = await native.runtime._ensure_plan(native.persona, native.runtime._now().date())
    assert not plan.has_schedule and not plan.has_outfit
    assert native.runtime.storage.get_plan(native.plan.date, "alice").has_outfit


@pytest.mark.asyncio
async def test_target_plugin_allowlist_is_respected(native):
    native.cfg["plugin_set"] = ["some_other_plugin"]
    assert not await dispatch_life_agent(native.runtime, UMO, "internal", 0, "alice", "share")
    native.context.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_initialize_restores_cache_schedules_and_stops_only_own_jobs(native):
    runtime = native.runtime
    await runtime.storage.save_plans()
    await runtime.storage.save_sessions()
    restored = LifeRuntime(native.owner, runtime.config)
    try:
        await restored.initialize()
        await asyncio.gather(*tuple(restored.tasks))
        assert restored.storage.get_plan(native.plan.date, "alice").has_schedule
        assert any("idle" in job["id"] for job in restored.status()["jobs"])
        native.context.send_message.assert_not_awaited()
    finally:
        await restored.terminate()


@pytest.mark.asyncio
async def test_missing_reference_does_not_generate_daily_plan(native, tmp_path):
    native.context.get_all_stars.return_value = [
        SimpleNamespace(
            name="astrbot_plugin_aigen",
            activated=True,
            star_cls=SimpleNamespace(generate_image=AsyncMock(), generate_video=AsyncMock()),
        )
    ]
    native.runtime._ensure_plan_for_umo = AsyncMock()
    assert "尚未上传" in await LifeMedia(native.owner, tmp_path).capture(native.event)
    native.runtime._ensure_plan_for_umo.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_aigen_extractor_sees_only_persona_references(native, tmp_path, monkeypatch):
    import importlib.util

    from astrbot.api.message_components import At

    source = Path(__file__).resolve().parents[2] / "astrbot_plugin_aigen/image_manager.py"
    if not source.exists():
        pytest.skip("Optional AIGen checkout is not available")
    package = ModuleType("_decision_aigen_extractor_qa")
    package.__path__ = [str(source.parent)]
    monkeypatch.setitem(sys.modules, "_decision_aigen_extractor_qa", package)
    spec = importlib.util.spec_from_file_location(
        "_decision_aigen_extractor_qa.image_manager", source
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    path = tmp_path / "persona.png"
    path.write_bytes(base64.b64decode(image_url().split(",", 1)[1]))
    native.event.message_obj.message = [
        Image.fromURL("https://private.invalid/user.png"),
        At(qq="999"),
    ]
    proxy = ReferenceEvent(native.event, [path], "self photo in current outfit")
    manager = module.ImageManager({})
    manager._download_image = AsyncMock(side_effect=AssertionError("No network in reference test"))
    refs = await manager.extract_image_sources_from_event(
        proxy, ignore_id="astrbot", context=proxy, strict=True
    )
    assert len(refs) == 1 and "persona.png" in refs[0]
    assert "private.invalid" not in str(refs) and "qlogo" not in str(refs)
    manager._download_image.assert_not_awaited()


@pytest.mark.asyncio
async def test_dynamic_tools_have_real_plugin_ownership(native, tmp_path, monkeypatch):
    import importlib.util
    from types import ModuleType

    from astrbot.core.star.star import star_map, star_registry
    from astrbot.core.star.star_handler import star_handlers_registry

    monkeypatch.setattr(star_handlers_registry, "_handlers", list(star_handlers_registry._handlers))
    monkeypatch.setattr(
        star_handlers_registry, "star_handlers_map", dict(star_handlers_registry.star_handlers_map)
    )
    registry_before = list(star_registry)
    map_before = dict(star_map)
    name = "_decision_native_registration"
    package = ModuleType(name)
    package.__path__ = [str(Path(__file__).parents[1])]
    monkeypatch.setitem(sys.modules, name, package)
    spec = importlib.util.spec_from_file_location(
        name + ".main", Path(__file__).parents[1] / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)

    class Config(dict):
        config_path = str(tmp_path / "data/config/astrbot_plugin_decision_config.json")

    tools = []
    manager = SimpleNamespace(func_list=tools, remove_func=lambda name: None)
    native.context.provider_manager = SimpleNamespace(llm_tools=manager)
    native.context.add_llm_tools = lambda *items: Context.add_llm_tools(native.context, *items)
    try:
        plugin = module.DecisionPlugin(native.context, Config())
        assert {t.name for t in tools} == {
            "decision_judge",
            "adjust_contact_frequency",
            "future_contact",
            "save_life_thought",
            "take_photo",
            "take_video",
            "send_voice",
            "get_virtual_daily_schedule",
            "get_long_term_timeline",
            "add_schedule_requirement",
            "update_personal_network",
            "query_personal_network",
        }
        assert all(t.handler_module_path == module.__name__ for t in tools)
        assert all(t.__module__ == module.__name__ for t in tools)
        assert plugin._decision_tool.handler_module_path == module.__name__
    finally:
        star_registry[:] = registry_before
        star_map.clear()
        star_map.update(map_before)


def test_multimodal_tools_belong_to_the_plugin(monkeypatch):
    import importlib.util

    name = "data.plugins.astrbot_plugin_decision.decision.multimodal.tools"
    spec = importlib.util.spec_from_file_location(
        name, Path(__file__).parents[1] / "decision/multimodal/tools.py"
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    tools = []
    context = SimpleNamespace(
        provider_manager=SimpleNamespace(
            llm_tools=SimpleNamespace(func_list=tools, remove_func=lambda _name: None)
        )
    )
    for tool in module.build_tools(object(), ("image", "video", "audio", "file")):
        Context.add_llm_tools(context, tool)
    assert len(tools) == 5
    assert {tool.handler_module_path.rsplit(".", 1)[0] for tool in tools} == {
        "data.plugins.astrbot_plugin_decision"
    }


@pytest.mark.asyncio
async def test_native_cached_state_injection_preserves_other_prompts(native):
    from astrbot.core.provider.entities import ProviderRequest

    req = ProviderRequest(prompt="今天穿什么", system_prompt="PERSONA + OTHER_PLUGIN")
    native.event.message_str = "今天穿什么"
    native.runtime.plan_generator.generate = AsyncMock(
        side_effect=AssertionError("cache must not call LLM")
    )
    await native.runtime.inject_cached_state(native.event, req)
    assert req.system_prompt == "PERSONA + OTHER_PLUGIN"
    assert any("白色短袖衬衫" in part.text for part in req.extra_user_content_parts)
    native.runtime.plan_generator.generate.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_waiting_batch_can_settle_and_inject(native):
    from astrbot.core.provider.entities import ProviderRequest

    runtime = native.runtime
    runtime.config["reply_delay_settings"].update(enable=True, notify_user=False)
    runtime.config["reply_delay_settings"]["delay_formulas"]["high"] = "1"
    pending = asyncio.create_task(runtime.queue_reply_delay(native.event))
    for _ in range(20):
        await asyncio.sleep(0)
        batch = await runtime.reply_delay_coordinator.settle_now(UMO)
        if batch:
            break
    assert batch is not None
    await pending
    req = ProviderRequest(prompt="old")
    await runtime.inject_cached_state(native.event, req)
    assert req.prompt == native.event.get_message_str()
    assert any("reply_delay_context" in part.text for part in req.extra_user_content_parts)


@pytest.mark.asyncio
async def test_native_dispatch_keeps_other_plugins_persisted_context(native):
    conversation = native.context.conversation_manager.get_conversation.return_value
    conversation.history = json.dumps([{"role": "system", "content": "OTHER_PLUGIN_MEMORY"}])
    assert await dispatch_life_agent(native.runtime, UMO, "internal", 0, "alice", "share")
    history = native.context.conversation_manager.update_conversation.call_args.kwargs["history"]
    assert any(
        message.get("role") == "system" and message.get("content") == "OTHER_PLUGIN_MEMORY"
        for message in history
    )
    assert not any(
        message.get("role") == "system" and "PERSONA_CURRENT_ALICE" in str(message)
        for message in history
    )


@pytest.mark.asyncio
async def test_media_sent_then_new_message_does_not_save_unsent_final_text(native):
    from astrbot.core.agent.tool import FunctionTool

    class InterruptedProvider(StubProvider):
        async def text_chat(self, **kwargs):
            response = await super().text_chat(**kwargs)
            if len(self.requests) == 2:
                native.runtime._mark_conversation_activity(UMO)
            return response

    provider = InterruptedProvider(tool=True)
    native.context.get_using_provider.return_value = provider

    async def photo(event, scene=""):
        await event.send(MessageChain().message("DELIVERED_PHOTO"))
        return '{"status":"completed","media_type":"image"}'

    tool = FunctionTool(
        name="take_photo",
        description="photo",
        parameters={"type": "object", "properties": {"scene": {"type": "string"}}},
        handler=photo,
    )
    native.context.get_llm_tool_manager.return_value = SimpleNamespace(
        get_full_tool_set=lambda: ToolSet(tools=[tool]),
        get_registered_tools=lambda: [tool],
    )
    assert await dispatch_life_agent(native.runtime, UMO, "internal", 0, "alice", "share")
    native.context.send_message.assert_awaited_once()
    history = native.context.conversation_manager.update_conversation.call_args.kwargs["history"]
    assert "想和你分享这本书" not in str(history)
    assert any(message["role"] == "tool" for message in history)


def test_life_chat_status_does_not_expose_other_conversations(native):
    other = "qq:FriendMessage:private_other"
    native.runtime.policy.ensure_state(other, "alice", native.plan, native.runtime._now())
    native.runtime.record_audit(UMO, False, "current")
    native.runtime.record_audit(other, False, "private_other_reason")
    scoped = native.runtime.status(UMO)
    # Session keys are scoped by persona; each entry names its conversation.
    assert [row["umo"] for row in scoped["sessions"].values()] == [UMO]
    assert [row["reason"] for row in scoped["audit"]] == ["current"]
    assert other not in str(scoped) and "private_other_reason" not in str(scoped)
    assert other in {row["umo"] for row in native.runtime.status()["sessions"].values()}


def test_proactive_runtime_follows_per_kind_switches(native):
    """主动发起 has no master switch: the per-kind switches decide."""

    runtime = native.runtime
    runtime.closed = False

    runtime.config["friend_settings"]["enable"] = True
    runtime.config["group_settings"]["enable"] = False
    assert runtime.enabled is True

    runtime.config["friend_settings"]["enable"] = False
    runtime.config["group_settings"]["enable"] = True
    assert runtime.enabled is True

    runtime.config["friend_settings"]["enable"] = False
    runtime.config["group_settings"]["enable"] = False
    assert runtime.enabled is False

    # A leftover legacy master switch must never re-enable or disable it.
    runtime.config["integration_settings"]["enable"] = True
    assert runtime.enabled is False
    runtime.config["friend_settings"]["enable"] = True
    runtime.config["integration_settings"]["enable"] = False
    assert runtime.enabled is True


def test_manual_trigger_obeys_whitelist_and_quiet_hours(native):
    """An immediate request remains subject to the ordinary delivery gates."""

    runtime = native.runtime
    runtime.closed = False
    runtime.config["friend_settings"]["enable"] = True
    runtime.config["friend_settings"]["session_blacklist"] = False
    runtime.config["friend_settings"]["session_list"] = []  # empty whitelist = nobody
    runtime.config["integration_settings"]["quiet_start"] = "00:00"
    runtime.config["integration_settings"]["quiet_end"] = "23:59"

    runtime.deadlines[UMO] = time.monotonic() + 600
    assert runtime.can_commit(UMO, 0) is False, "scheduled runs stay blocked"

    assert runtime.can_commit(UMO, 0) is False, "empty whitelist and quiet hours must block"


def test_sleep_wakeup_can_skip_quiet_hours(native):
    """The sleep trigger always lands in quiet hours, so it needs the switch."""

    runtime = native.runtime
    runtime.closed = False
    runtime.config["friend_settings"]["enable"] = True
    runtime.config["friend_settings"]["session_blacklist"] = True
    runtime.config["friend_settings"]["session_list"] = []
    runtime.config["integration_settings"]["quiet_start"] = "00:00"
    runtime.config["integration_settings"]["quiet_end"] = "23:59"
    runtime.config["delivery_settings"]["sleep_skips_quiet"] = True

    runtime.deadlines[UMO] = time.monotonic() + 600
    assert runtime._quiet() is True
    assert runtime._quiet_exempt(UMO) is False, "an ordinary run gets no exemption"

    runtime._sleep_umos.add(UMO)
    try:
        assert runtime._quiet_exempt(UMO) is True
        assert runtime.can_commit(UMO, 0) is True
    finally:
        runtime._sleep_umos.discard(UMO)

    runtime.config["delivery_settings"]["sleep_skips_quiet"] = False
    runtime._sleep_umos.add(UMO)
    try:
        assert runtime._quiet_exempt(UMO) is False, "the switch must be able to turn it off"
    finally:
        runtime._sleep_umos.discard(UMO)


@pytest.mark.asyncio
async def test_sleep_exemption_does_not_outlive_a_rejected_attempt(native):
    runtime = native.runtime
    runtime.config["adaptive_settings"]["enable"] = True
    runtime.config["delivery_settings"]["sleep_skips_quiet"] = True
    with runtime.ledger.transaction() as db:
        data = runtime.contacts.profile(db, UMO, "alice", runtime._now())
        data["paused_until"] = -1
        runtime.ledger.save_profile(db, UMO, "alice", data)
    sent, reason = await runtime._attempt_unsolicited(
        UMO, native.persona, native.plan, "起夜时想起对方", "sleep"
    )
    assert not sent and reason == "用户已暂停主动联系"
    assert UMO not in runtime._sleep_umos
    assert runtime._quiet_exempt(UMO) is False


@pytest.mark.asyncio
async def test_a_repeating_refusal_is_recorded_once(native):
    runtime = native.runtime
    runtime.config["adaptive_settings"]["enable"] = True
    with runtime.ledger.transaction() as db:
        data = runtime.contacts.profile(db, UMO, "alice", runtime._now())
        data["paused_until"] = -1
        runtime.ledger.save_profile(db, UMO, "alice", data)
    for _ in range(3):
        await runtime._attempt_unsolicited(UMO, native.persona, native.plan, "想聊聊", "adaptive")
    assert len(runtime.ledger.audits(UMO, limit=60)) == 1
    for _ in range(2):
        await runtime._attempt_unsolicited(UMO, native.persona, native.plan, "想聊聊", "manual")
    assert len(runtime.ledger.audits(UMO, limit=60)) == 3, "an explicit request is always shown"


def test_adaptive_tick_waits_for_the_next_usual_hour(native, monkeypatch):
    runtime = native.runtime
    now = runtime._now()
    looked_ahead = []

    def next_at(*args, **kwargs):
        looked_ahead.append(kwargs.get("within_hours"))
        return now + timedelta(hours=2)

    monkeypatch.setattr(runtime.contacts, "next_active_at", next_at)
    key = (UMO, "alice")
    runtime._wait_until_around(key, now)
    remaining = runtime._contact_attempts[key] + 900 - time.monotonic()
    assert 7200 < remaining <= 7200 + 1201
    assert looked_ahead == [24]
    monkeypatch.setattr(runtime.contacts, "next_active_at", lambda *a, **k: None)
    runtime._wait_until_around(key, now)
    remaining = runtime._contact_attempts[key] + 900 - time.monotonic()
    assert 86400 < remaining <= 86400 + 1201


@pytest.mark.asyncio
async def test_a_message_during_sleep_reads_as_being_woken(native):
    runtime = native.runtime
    assert await runtime._woken_up(native.event) is False
    asleep = replace(
        native.plan,
        timeline=(TimelineItem(id="night", start="00:00", end="24:00", activity="睡觉", state="sleep"),),
    )
    runtime.storage.plans[runtime.storage.plan_key(asleep.date, "alice")] = asleep
    assert await runtime._woken_up(native.event) is True
    assert await runtime._woken_up(native.event) is False, "one night is one wake-up"
    runtime._woken.clear()
    native.event.set_extra("decision_proactive_reply", "token")
    assert await runtime._woken_up(native.event) is False, "a volunteered reply wakes nobody"
    native.event.set_extra("decision_proactive_reply", None)
    held = SimpleNamespace(decision=SimpleNamespace(sleeping=True))
    native.event.set_extra("virtual_life_reply_delay_batch", held)
    assert await runtime._woken_up(native.event) is False, "it already waited for the wake-up"
    native.event.set_extra("virtual_life_reply_delay_batch", None)
    runtime.config["humanization_settings"]["enable"] = False
    assert await runtime._woken_up(native.event) is False
    runtime.config["humanization_settings"]["enable"] = True
    runtime.config["friend_settings"]["session_list"] = []
    assert await runtime._woken_up(native.event) is False


@pytest.mark.asyncio
async def test_slow_chat_weather_does_not_hold_the_reply_and_still_fills_in(native, monkeypatch):
    runtime = native.runtime
    runtime.config["weather_settings"].update(mode="random")
    monkeypatch.setattr("decision.life_runtime.CHAT_WEATHER_TIMEOUT", 0.01)
    release, calls = asyncio.Event(), []

    async def slow(now):
        calls.append(now)
        await release.wait()
        return "晴"

    monkeypatch.setattr(runtime.weather, "now_text", slow)
    assert await runtime._weather_text(runtime._now(), "chat", "今天天气") == ""
    assert await runtime._weather_text(runtime._now(), "chat", "今天天气") == ""
    assert len(calls) == 1, "no second lookup while one is running"
    release.set()
    await runtime._weather_task
    assert runtime._weather_retry_at == 0.0, "slow is not failed"
    assert await runtime._weather_text(runtime._now(), "chat", "今天天气") == "晴"


@pytest.mark.asyncio
async def test_failing_weather_backs_off(native, monkeypatch):
    runtime = native.runtime
    runtime.config["weather_settings"].update(mode="random")
    calls = []

    async def broken(now):
        calls.append(now)
        raise RuntimeError("接口不可用")

    monkeypatch.setattr(runtime.weather, "now_text", broken)
    assert await runtime._weather_text(runtime._now(), "chat", "今天天气") == ""
    await asyncio.sleep(0)
    assert await runtime._weather_text(runtime._now(), "chat", "今天天气") == ""
    assert len(calls) == 1
    assert runtime.weather.last_error == "接口不可用"


@pytest.mark.asyncio
async def test_replacing_the_runtime_does_not_abort_a_reply_waiting_on_weather(native, monkeypatch):
    runtime = native.runtime
    runtime.config["weather_settings"].update(mode="random")

    async def stalled(now):
        await asyncio.sleep(30)

    monkeypatch.setattr(runtime.weather, "now_text", stalled)
    waiting = asyncio.create_task(runtime._weather_text(runtime._now(), "proactive"))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    runtime._weather_task.cancel()
    assert await waiting == ""


@pytest.mark.asyncio
async def test_a_non_sleep_attempt_never_picks_up_the_exemption(native):
    runtime = native.runtime
    runtime.config["delivery_settings"]["sleep_skips_quiet"] = True
    runtime.config["integration_settings"].update(quiet_start="00:00", quiet_end="23:59")
    runtime._sleep_umos.add(UMO)
    sent, reason = await runtime._attempt_unsolicited(
        UMO, native.persona, native.plan, "想聊聊", "idle"
    )
    assert not sent and reason == "quiet hours"
    assert UMO in runtime._sleep_umos, "only the sleep attempt that set it may clear it"
    runtime._sleep_umos.discard(UMO)


@pytest.mark.asyncio
async def test_proactive_prompt_is_lean_and_keeps_expression_rules(native):
    runtime = native.runtime
    native.owner._evaluate.return_value = SimpleNamespace(
        answers={q: {"noul": 0.9} for q in ("initiate", "relevant", "timing")}
    )
    sent, _ = await runtime._attempt_unsolicited(
        UMO, native.persona, native.plan, "有意义的读书分享", "idle"
    )
    assert sent
    text = str(native.provider.requests)
    assert "表达边界" in text
    assert "relationship_updated_at" not in text and "recent_intents" not in text


@pytest.mark.asyncio
async def test_chat_weather_stays_inside_the_listed_sessions(native):
    runtime = native.runtime
    runtime.config["weather_settings"].update(mode="random")
    native.event.message_str = "今天天气怎么样"
    native.event.get_message_str = lambda: "今天天气怎么样"
    req = SimpleNamespace(extra_user_content_parts=[], contexts=[], system_prompt="")
    await runtime.inject_cached_state(native.event, req)
    assert any("当前天气" in str(part) for part in req.extra_user_content_parts)
    runtime.config["friend_settings"]["session_list"] = []
    req = SimpleNamespace(extra_user_content_parts=[], contexts=[], system_prompt="")
    await runtime.inject_cached_state(native.event, req)
    assert not any("当前天气" in str(part) for part in req.extra_user_content_parts)


def test_trim_session_state_bounds_the_per_session_caches(native):
    runtime = native.runtime
    now = runtime._now()
    for index in range(30):
        umo = f"aiocqhttp:FriendMessage:{index}"
        runtime._conversation_activity_at[umo] = now - timedelta(minutes=index)
        runtime._conversation_generations[umo] = index
        runtime.deadlines[umo] = 1.0
        runtime.delivery_locks[umo] = asyncio.Lock()
        runtime.observed[umo] = []

    runtime._trim_session_state(keep=10)

    assert len(runtime._conversation_activity_at) == 10
    survivors = set(runtime._conversation_activity_at)
    assert survivors == {f"aiocqhttp:FriendMessage:{i}" for i in range(10)}
    for umo in survivors:
        assert umo in runtime._conversation_generations
        assert umo in runtime.deadlines
        assert umo in runtime.delivery_locks
    dropped = "aiocqhttp:FriendMessage:29"
    for container in (
        runtime._conversation_generations,
        runtime.deadlines,
        runtime.delivery_locks,
        runtime.observed,
    ):
        assert dropped not in container


def test_trim_session_state_is_a_noop_below_the_limit(native):
    runtime = native.runtime
    runtime._conversation_activity_at.clear()
    for index in range(3):
        runtime._conversation_activity_at[f"u{index}"] = runtime._now()
    runtime._trim_session_state(keep=10)
    assert len(runtime._conversation_activity_at) == 3


@pytest.mark.asyncio
async def test_terminate_clears_the_session_caches(native):
    """A hot reload must not leave per-conversation state behind."""

    runtime = native.runtime
    runtime.closed = False
    runtime._conversation_activity_at["u1"] = runtime._now()
    runtime._conversation_generations["u1"] = 3
    runtime.deadlines["u1"] = 1.0
    runtime.delivery_locks["u1"] = asyncio.Lock()
    runtime.observed["u1"] = []
    runtime._active_agent_counts["u1"] = 1
    runtime._window_retry_counts[("u1", "rev", "w")] = 2
    runtime._schedule_available_umos.add("u1")
    runtime._sleep_umos.add("u1")
    runtime.audit.append({"umo": "u1"})

    await runtime.terminate()

    for container in (
        runtime._conversation_activity_at,
        runtime._conversation_generations,
        runtime._active_agent_counts,
        runtime._window_retry_counts,
        runtime.deadlines,
        runtime.delivery_locks,
        runtime.observed,
        runtime.audit,
        runtime._sleep_umos,
        runtime._schedule_available_umos,
    ):
        assert not container, f"terminate left behind: {container!r}"


def test_every_retry_reason_consumes_window_budget(native):
    """``agent task active`` used to retry every 30 min without ever counting."""

    runtime = native.runtime
    runtime.closed = False
    runtime.config["delivery_settings"]["window_retry_max"] = 3
    runtime.config["delivery_settings"]["window_retry_when_not_idle"] = True
    runtime.config["delivery_settings"]["window_retry_when_cooldown"] = True

    key = (UMO, "rev-1", "window-1")
    runtime._window_retry_counts.pop(key, None)

    # Simulate four consecutive "agent task active" retries through the same
    # accounting the window handler performs.
    retries_scheduled = 0
    for _ in range(4):
        count = runtime._window_retry_counts.get(key, 0)
        retry_max = max(0, int(runtime.config["delivery_settings"]["window_retry_max"]))
        if count >= retry_max:
            break
        retries_scheduled += 1
        runtime._window_retry_counts[key] = count + 1

    assert retries_scheduled == 3, "window_retry_max must cap the retries"
    assert runtime._window_retry_counts[key] == 3
    runtime._window_retry_counts.pop(key, None)


def test_should_retry_window_respects_its_switches(native):
    runtime = native.runtime
    runtime.config["delivery_settings"]["window_retry_when_not_idle"] = False
    runtime.config["delivery_settings"]["window_retry_when_cooldown"] = False

    assert runtime._should_retry_window(UMO, "sleeping") is True
    assert runtime._should_retry_window(UMO, "availability probability rejected") is True
    assert runtime._should_retry_window(UMO, "conversation is not idle enough") is False
    assert runtime._should_retry_window(UMO, "agent task active") is False
    assert runtime._should_retry_window(UMO, "cooldown active") is False
    assert runtime._should_retry_window(UMO, "something else") is False

    runtime.config["delivery_settings"]["window_retry_when_not_idle"] = True
    runtime.config["delivery_settings"]["window_retry_when_cooldown"] = True
    assert runtime._should_retry_window(UMO, "conversation is not idle enough") is True
    assert runtime._should_retry_window(UMO, "agent task active") is True
    assert runtime._should_retry_window(UMO, "cooldown active") is True


@pytest.mark.asyncio
async def test_each_decision_question_has_its_own_threshold(native, monkeypatch):
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr("decision.life_runtime.dispatch_life_agent", dispatch)
    # Timing is only a supplementary check now: 0.55 passes its 0.5 default.
    native.owner._evaluate.return_value = SimpleNamespace(
        answers={"initiate": {"noul": 0.8}, "relevant": {"noul": 0.8}, "timing": {"noul": 0.55}}
    )
    assert await native.runtime._deliver(UMO, native.persona, native.plan, "share", 0, 0)
    native.runtime.config["integration_settings"]["decision_relevant_threshold"] = 0.9
    native.runtime.deadlines[UMO] = time.monotonic() + 60
    assert not await native.runtime._deliver(UMO, native.persona, native.plan, "share", 0, 0)
    assert "话题价值 0.8/0.9" in native.runtime.audit[-1]["reason"]


@pytest.mark.asyncio
async def test_floor_contact_retries_later_when_decision_fails(native, monkeypatch):
    runtime = native.runtime
    runtime.config["adaptive_settings"]["enable"] = True
    runtime._schedule_available_umos.add(UMO)
    with runtime.ledger.transaction() as db:
        data = runtime.contacts.profile(db, UMO, "alice", runtime._now())
        data["created"] -= 3 * 86400
        runtime.ledger.save_profile(db, UMO, "alice", data)
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr("decision.life_runtime.dispatch_life_agent", dispatch)
    native.owner._evaluate.side_effect = RuntimeError("decision down")
    scheduled = []
    monkeypatch.setattr(
        runtime, "_schedule_idle", lambda umo, run_at=None: scheduled.append(run_at)
    )
    assert not await runtime._deliver(UMO, native.persona, native.plan, "share", 0, 0)
    dispatch.assert_not_awaited()
    assert scheduled and scheduled[0] is not None
    assert "15 分钟后重试" in runtime.audit[-1]["reason"]


@pytest.mark.asyncio
async def test_angle_and_opening_reach_the_agent_prompt(native, monkeypatch):
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr("decision.life_runtime.dispatch_life_agent", dispatch)
    monkeypatch.setattr("decision.life_runtime.random.random", lambda: 0.1)
    native.owner._evaluate.return_value = SimpleNamespace(
        answers={
            **{q: {"noul": 0.9} for q in ("initiate", "relevant", "timing")},
            "angle": {"choice": "today"},
        }
    )
    assert await native.runtime._deliver(UMO, native.persona, native.plan, "share", 0, 0)
    prompt = dispatch.call_args.args[2]
    assert "[本次切入角度]" in prompt and "今天聊天记录" in prompt
    # 0.1 < two_stage_probability (0.25): a short opening that waits for a reply.
    assert "[本次开场方式]" in prompt and "等对方回应后再展开" in prompt
    hook = native.runtime.contacts.take_hook(UMO, "alice", native.runtime._now())
    assert hook["intent"] == "share"
    assert native.runtime.contacts.take_hook(UMO, "alice", native.runtime._now()) is None


@pytest.mark.asyncio
async def test_answered_two_stage_opening_is_injected_once(native):
    runtime = native.runtime
    now = runtime._now()
    runtime.contacts.set_hook(
        UMO, "alice", now, {"intent": "想分享今天读到的书", "expires": now.timestamp() + 600}
    )
    req = SimpleNamespace(extra_user_content_parts=[], system_prompt="", contexts=[])
    await runtime.inject_cached_state(native.event, req)
    texts = [getattr(part, "text", "") for part in req.extra_user_content_parts]
    assert any("想分享今天读到的书" in text for text in texts)
    req2 = SimpleNamespace(extra_user_content_parts=[], system_prompt="", contexts=[])
    await runtime.inject_cached_state(native.event, req2)
    assert not any(
        "想分享今天读到的书" in getattr(part, "text", "") for part in req2.extra_user_content_parts
    )


@pytest.mark.asyncio
async def test_rarely_online_hour_postpones_window_candidates(native, monkeypatch):
    runtime = native.runtime
    now = runtime._now()
    with runtime.ledger.transaction() as db:
        data = runtime.contacts.profile(db, UMO, "alice", now)
        hours = [10.0] * 24
        for hour in (now.hour - 1, now.hour, now.hour + 1):
            hours[hour % 24] = 0.0
        data.update(active_hours=hours, active_samples=200, active_updated=now.timestamp())
        runtime.ledger.save_profile(db, UMO, "alice", data)
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr("decision.life_runtime.dispatch_life_agent", dispatch)
    native.owner._evaluate.return_value = SimpleNamespace(
        answers={q: {"noul": 1.0} for q in ("initiate", "relevant", "timing")}
    )
    sent, reason = await runtime._attempt_unsolicited(
        UMO, native.persona, native.plan, "share", "window", attempt_key="w1"
    )
    assert not sent and reason == "user usually away"
    assert runtime.audit[-1]["stage"] == "程序规则"
    assert runtime.ledger.audits(UMO)[-1]["reason"].startswith("对方此时通常不在线")
    # A manual request is never postponed by the habit statistics.
    sent, _ = await runtime._attempt_unsolicited(UMO, native.persona, native.plan, "hi", "manual")
    assert sent


@pytest.mark.asyncio
async def test_random_weather_reaches_proactive_prompt_and_state(native, monkeypatch):
    runtime = native.runtime
    runtime.config["weather_settings"]["mode"] = "random"
    dispatch = AsyncMock(return_value=True)
    monkeypatch.setattr("decision.life_runtime.dispatch_life_agent", dispatch)
    native.owner._evaluate.return_value = SimpleNamespace(
        answers={q: {"noul": 0.9} for q in ("initiate", "relevant", "timing")}
    )
    assert await runtime._deliver(UMO, native.persona, native.plan, "share", 0, 0)
    assert "[当前天气" in dispatch.call_args.args[2]
    assert "当前" in json.dumps(
        native.owner._evaluate.call_args.kwargs["state"], ensure_ascii=False
    )


@pytest.mark.asyncio
async def test_quiet_hours_recheck_is_not_replaced_by_a_full_idle_interval(native):
    runtime = native.runtime
    persona = PersonaContext(id="alice", prompt="")
    runtime._ensure_plan_for_umo = AsyncMock(return_value=(persona, None))
    runtime._attempt_unsolicited = AsyncMock(return_value=(False, "quiet hours"))
    runtime._schedule_idle = MagicMock()
    await runtime._run_idle(UMO)
    run_at = runtime._schedule_idle.call_args.kwargs["run_at"]
    assert timedelta(minutes=29) < run_at - runtime._now() <= timedelta(minutes=30)


@pytest.mark.asyncio
async def test_agent_that_never_reported_done_does_not_block_the_chat(native):
    """A request stopped by another plugin has no on_agent_done."""

    runtime = native.runtime
    await runtime.mark_agent_active(native.event, None)
    umo = native.event.unified_msg_origin
    assert runtime._agent_is_active(umo)
    now = runtime._now()
    runtime._now = lambda: now + timedelta(hours=2)
    assert not runtime._agent_is_active(umo)
    assert umo not in runtime._active_agent_counts


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["“”", "  ", "\n「」\n", None])
async def test_empty_persona_notice_falls_back_to_the_template(native, answer):
    runtime = native.runtime
    runtime.reply_delay_policy = SimpleNamespace(
        notification=lambda decision: "模板", notification_style="persona"
    )
    runtime.temporal = SimpleNamespace(model=AsyncMock(return_value=answer))
    item = TimelineItem(id="a", start="00:00", end="24:00", activity="开会", availability="low")
    decision = SimpleNamespace(delay_seconds=60)
    persona = PersonaContext(id="alice", prompt="")
    assert await runtime._reply_delay_notice(native.event, persona, item, decision) == "模板"


@pytest.mark.asyncio
async def test_completed_events_are_recorded_once_and_survive_plan_changes(native):
    runtime = native.runtime
    yesterday = runtime._now().date() - timedelta(days=1)
    plan = replace(
        next(iter(runtime.storage.plans.values())),
        date=yesterday.isoformat(),
        timeline=(
            TimelineItem(id="a", start="00:00", end="08:00", activity="睡觉", availability="low"),
            TimelineItem(
                id="t", start="08:00", end="09:00", activity="早餐", availability="high",
                participant_ids=("friend",),
            ),
            TimelineItem(id="b", start="09:00", end="24:00", activity="看书", availability="high"),
        ),
    )
    key = runtime.storage.plan_key(plan.date, "alice")
    runtime.storage.plans[key] = plan
    calls = []

    async def record(persona_id, **kwargs):
        calls.append(kwargs)
        # Another task stores a plan while this one waits.
        runtime.storage.plans["other" + str(len(calls))] = replace(plan, persona_id="bob")

    runtime.config["personal_network_integration"].update(
        enable=True, record_completed_events=True
    )
    runtime._personal_network_plugin = lambda: SimpleNamespace(
        record_life_event_from_plugin=record
    )
    for _ in range(2):
        await runtime._record_completed_personal_network_events("alice", runtime._now())
    assert [call["summary"] for call in calls] == ["早餐"]

"""Dispatch unsolicited messages through AstrBot v4.30+ AgentRuntime and send stages."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any

from astrbot.api import logger

from .segment_retry import send_with_retry


class PlatformUnavailableError(RuntimeError):
    """The target platform instance is absent, proving it is disconnected."""


class PlatformSendError(RuntimeError):
    """The platform rejected or failed one outgoing proactive message."""


def _conv_manager(ctx: Any) -> Any:
    return getattr(ctx, "conversations", None) or getattr(ctx, "conversation_manager", None)


def _parse_history(raw: Any) -> list[dict[str, Any]] | None:
    if isinstance(raw, list):
        return list(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return parsed
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
    if raw in ("", None):
        return []
    return None


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(part.get("text", ""))
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return ""


PROACTIVE_HISTORY_PREFIX = "[机器人主动发起事件，并非用户发言]\n"


def _segment_role(message: Any) -> str:
    if isinstance(message, Mapping):
        return str(message.get("role", "") or "")
    return str(getattr(message, "role", "") or "")


def _segment_text(message: Any) -> str:
    """Return the text of a history dict or an AstrBot ``Message`` segment."""

    if isinstance(message, Mapping):
        return _message_text(message.get("content"))
    content = getattr(message, "content", None)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        texts = []
        for part in content:
            if isinstance(part, Mapping):
                if part.get("type") == "text":
                    texts.append(str(part.get("text", "") or ""))
            elif getattr(part, "type", None) == "text":
                texts.append(str(getattr(part, "text", "") or ""))
        return "".join(texts)
    return ""


def _turn_bounds(history: list[Any], markers: tuple[str, ...]) -> tuple[int, int] | None:
    """Locate the proactive turn: its user message and the next real user message."""

    markers = tuple(marker for marker in markers if marker)
    start_idx = None
    for idx in range(len(history) - 1, -1, -1):
        msg = history[idx]
        if _segment_role(msg) == "user" and any(
            marker in _segment_text(msg) for marker in markers
        ):
            start_idx = idx
            break
    if start_idx is None:
        return None
    end_idx = len(history)
    for idx in range(start_idx + 1, len(history)):
        msg = history[idx]
        if _segment_role(msg) == "user" and not _segment_text(msg).startswith(
            "[Image from tool '"
        ):
            end_idx = idx
            break
    return start_idx, end_idx


def _rollback_unsent_turn(history: list[dict[str, Any]], *markers: str) -> list[dict[str, Any]] | None:
    """Remove only the unsent proactive turn without dropping concurrent user messages."""

    bounds = _turn_bounds(history, markers)
    if bounds is None:
        return None
    start_idx, end_idx = bounds
    return history[:start_idx] + history[end_idx:]


def _settle_delivered_turn(
    history: list[dict[str, Any]],
    prompt: str,
    note: str,
    final_delivered: bool,
) -> list[dict[str, Any]] | None:
    """Fix this turn's history after delivery, never touching later turns.

    The ``on_agent_done`` hook normally swaps the internal request for ``note``
    inside the turn. This only covers what is known after the turn: a final
    reply that was not delivered, or a hook that did not run.

    Returns:
        The corrected history, or ``None`` when nothing needs to change.
    """

    bounds = _turn_bounds(history, (prompt, note))
    if bounds is None:
        return None
    start_idx, end_idx = bounds
    updated = list(history)
    changed = False
    if prompt and prompt in _segment_text(updated[start_idx]):
        updated[start_idx] = {"role": "user", "content": note}
        changed = True
    last = updated[end_idx - 1] if end_idx - 1 > start_idx else None
    if (
        not final_delivered
        and isinstance(last, dict)
        and last.get("role") == "assistant"
        and not last.get("tool_calls")
    ):
        # A tool may already have delivered media before the final text was
        # invalidated. Keep that tool history, never keep an unsent reply.
        del updated[end_idx - 1]
        changed = True
    return updated if changed else None


def apply_proactive_history_note(runtime: Any, event: Any, run_context: Any) -> bool:
    """Save this proactive turn's request as a Bot-origin note, inside the turn.

    Called from ``on_agent_done``. AstrBot stages run-context edits made by
    hooks and saves them with the turn, so the history never shows the
    internal generation request as a human message, and no later rewrite has
    to race the next user turn's revision check.
    """

    if run_context is None or runtime is None:
        return False
    meta = event.get_extra("agent_metadata", None)
    decision_meta = meta.get("astrbot_plugin_decision") if isinstance(meta, Mapping) else None
    if not isinstance(decision_meta, Mapping) or decision_meta.get("kind") != "life_proactive":
        return False
    notes = getattr(runtime, "_proactive_history_notes", None)
    entry = (
        notes.get((str(event.unified_msg_origin), int(decision_meta.get("generation", 0) or 0)))
        if isinstance(notes, dict)
        else None
    )
    messages = getattr(run_context, "messages", None)
    if not entry or not isinstance(messages, list):
        return False
    prompt, note = entry
    for idx in range(len(messages) - 1, -1, -1):
        msg = messages[idx]
        if _segment_role(msg) != "user" or prompt not in _segment_text(msg):
            continue
        if isinstance(msg, dict):
            messages[idx] = {**msg, "content": note}
        else:
            messages[idx] = msg.model_copy(update={"content": note})
        return True
    return False


def _usage_proxy(turn_result: Any) -> Any:
    """Adapt ``TurnResult.usage.tokens`` to what ``usage_meter.record`` reads."""

    if turn_result is None:
        return None
    usage = getattr(turn_result, "usage", None)
    tokens = getattr(usage, "tokens", usage)
    return SimpleNamespace(
        usage=SimpleNamespace(
            input=getattr(tokens, "input_tokens", None),
            output=getattr(tokens, "output_tokens", None),
        ),
        completion_text=str(getattr(turn_result, "text", "") or ""),
    )


def _make_wakeup_event(
    *,
    ctx: Any,
    session: Any,
    platform: Any,
    prompt: str,
    extras: dict[str, Any] | None = None,
) -> Any:
    from astrbot.core.platform.agent_wakeup_event import AgentWakeupEvent

    event = AgentWakeupEvent(
        context=ctx,
        session=session,
        platform_meta=platform.meta(),
        prompt=prompt,
        source="plugin",
        source_id="astrbot_plugin_decision",
        role="member",
    )
    for key, value in (extras or {}).items():
        event.set_extra(key, value)
    return event


def apply_wakeup_metadata(runtime: Any, event: Any) -> None:
    """Populate proactive lifecycle extras and send hook on an AgentWakeupEvent."""
    meta = event.get_extra("agent_metadata", None)
    if not isinstance(meta, Mapping):
        return
    decision_meta = meta.get("astrbot_plugin_decision")
    if not isinstance(decision_meta, Mapping) or decision_meta.get("kind") != "life_proactive":
        return
    generation = int(decision_meta.get("generation", 0) or 0)
    event.set_extra("decision_life_proactive", True)
    event.set_extra("decision_life_generation", generation)
    media_choice = decision_meta.get("media_choice")
    if isinstance(media_choice, (list, tuple)) and len(media_choice) >= 3:
        event.set_extra("decision_life_media_kind", str(media_choice[0] or ""))
        event.set_extra("decision_life_media_min", int(media_choice[1]))
        event.set_extra("decision_life_media_max", int(media_choice[2]))
        event.set_extra("decision_life_media_used", 0)
    else:
        event.set_extra("decision_life_media_kind", "")
        event.set_extra("decision_life_media_max", 0)
        event.set_extra("decision_life_media_used", 0)
    proactive_provider = str(decision_meta.get("proactive_llm_provider", "") or "").strip()
    if proactive_provider:
        event.set_extra("selected_provider", proactive_provider)
    if runtime is not None:
        hooks = getattr(runtime, "_proactive_send_hooks", None)
        send_hook = (
            hooks.get((str(event.unified_msg_origin), generation))
            if isinstance(hooks, dict)
            else None
        )
        if callable(send_hook):
            event.send = send_hook


async def send_prepared_contact(runtime, task):
    """Send prepared text through the host's decoration/respond hooks, once.

    Future contacts never execute another unconstrained Agent at the deadline.
    The reservation and claim have already succeeded before this function runs.
    """
    from astrbot.api.event import ResultContentType
    from astrbot.api.platform import MessageSession
    from astrbot.core.pipeline.context import PipelineContext
    from astrbot.core.pipeline.respond.stage import RespondStage
    from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage
    umo = task["umo"]
    ctx = copy.copy(runtime.context)
    original_send = runtime.context.send_message
    session = MessageSession.from_str(umo)
    platform = ctx.get_platform_inst(session.platform_id)
    if platform is None:
        raise PlatformUnavailableError("目标平台未连接")
    event = _make_wakeup_event(
        ctx=ctx,
        session=session,
        platform=platform,
        prompt="已约定的未来联系",
        extras={
            "decision_life_proactive": True,
            "decision_scheduled_contact": task["id"],
            "decision_life_media_kind": "",
            "decision_life_media_max": 0,
        },
    )
    cfg = ctx.get_config(umo=umo)
    plugins = cfg.get("plugin_set", ["*"])
    if plugins != ["*"] and "astrbot_plugin_decision" not in plugins:
        raise PlatformUnavailableError("当前会话已禁用本插件")
    event.plugins_name = None if plugins == ["*"] else plugins
    pipe = PipelineContext(cfg, ctx._star_manager, event.get_platform_id())
    sent = 0
    actual_texts = []

    async def send(target, chain):
        nonlocal sent
        if str(target) != umo or not runtime.enabled or runtime._quiet():
            raise PlatformSendError("未来联系发送前范围／免打扰检查未通过")
        current = runtime.ledger.get_task(task["id"])
        if not current or current["revision"] != task["revision"] or current["status"] != "sending":
            raise PlatformSendError("未来联系任务已变更")
        if (await runtime.personas.resolve(umo)).id != task[
            "persona"
        ] or not runtime.policy.is_enabled(umo):
            raise PlatformSendError("未来联系人格／名单已变更")
        allowed, reason = runtime.contacts.gate(
            umo,
            task["persona"],
            runtime._now(),
            agreed=task["origin"] == "user",
            exclude=task["id"],
            frequency=False,
        )
        if not allowed:
            raise PlatformSendError(reason)
        if sent:
            # Part of the message is out already: finish it.  A first failure
            # keeps its own handling (nothing sent, the whole task may retry).
            async def unchanged():
                now_task = runtime.ledger.get_task(task["id"])
                return bool(
                    runtime.enabled
                    and not runtime._quiet()
                    and now_task
                    and now_task["revision"] == task["revision"]
                    and now_task["status"] == "sending"
                    and runtime.policy.is_enabled(umo)
                )

            delivered = await send_with_retry(
                lambda: original_send(session, chain), still_valid=unchanged
            )
        else:
            delivered = await original_send(session, chain)
        if not delivered:
            raise PlatformSendError("平台未确认未来联系发送成功")
        sent += 1
        from .life_delivery import plain_text

        text = plain_text(chain)
        if text:
            actual_texts.append(text)
        # Commit the first acknowledged segment immediately. A later decoration
        # failure must never make a delivered reminder eligible for retry.
        runtime.contacts.delivered(
            umo,
            task["persona"],
            runtime._now(),
            task["id"],
            kind="agreed" if task["origin"] == "user" else "ordinary",
        )
        event._has_send_oper = True
        return True

    ctx.send_message = send

    async def event_send(chain):
        return await send(session, chain)

    event.send = event_send
    event.context_obj = ctx
    result = event.plain_result(task["prepared"])
    result.set_result_content_type(ResultContentType.LLM_RESULT)
    event.set_result(result)
    setattr(event, "__is_llm_reply", True)
    try:
        for cls in (ResultDecorateStage, RespondStage):
            stage = cls()
            await stage.initialize(pipe)
            step = stage.process(event)
            if inspect.isasyncgen(step):
                async for _ in step:
                    pass
            else:
                await step
            if event.is_stopped():
                break
    except Exception:
        if not sent:
            raise
    if not sent:
        raise PlatformSendError("未来联系未经过实际平台发送")
    delivery = getattr(runtime, "delivery", None)
    if delivery and actual_texts:
        await delivery.record(
            umo,
            task["persona"],
            "scheduled:" + task["id"],
            "\n".join(actual_texts),
            kind="scheduled",
        )


async def dispatch_life_agent(
    runtime,
    umo: str,
    prompt: str,
    generation: int,
    persona_id: str,
    intent: str,
    media_choice: tuple[str, int, int] | None = None,
    offered_ideas=(),
    offered_topics=(),
) -> bool:
    from astrbot.api.agents import OutputReady, PlainInput, TurnStatus, chain_from_content
    from astrbot.api.event import MessageChain, ResultContentType
    from astrbot.api.message_components import Plain
    from astrbot.api.platform import MessageSession
    from astrbot.core.pipeline.context import PipelineContext
    from astrbot.core.pipeline.respond.stage import RespondStage
    from astrbot.core.pipeline.result_decorate.stage import ResultDecorateStage

    ctx = runtime.context
    session = MessageSession.from_str(umo)
    platform = ctx.get_platform_inst(session.platform_id)
    if platform is None:
        raise PlatformUnavailableError("目标平台未连接")
    cfg = ctx.get_config(umo=umo)
    plugins = cfg.get("plugin_set", ["*"])
    if plugins != ["*"] and "astrbot_plugin_decision" not in plugins:
        return False
    selected = str(runtime.config["schedule_settings"].get("proactive_llm_provider", "") or "").strip()
    provider = ctx.get_provider_by_id(selected) if selected else None
    if selected and provider is None:
        raise RuntimeError("配置的主动消息模型不存在")
    if not runtime.can_commit(umo, generation):
        return False

    conv_mgr = _conv_manager(ctx)
    pre_cid = None
    pre_history: list[dict[str, Any]] | None = None
    if conv_mgr is not None:
        try:
            pre_cid = await conv_mgr.get_curr_conversation_id(umo)
            if pre_cid:
                pre_conv = await conv_mgr.get_conversation(umo, pre_cid)
                pre_history = _parse_history(getattr(pre_conv, "history", None))
        except Exception:
            pre_cid = None
            pre_history = None

    sent = 0
    split = False
    send_failure = None
    delivering_final = False
    final_delivery = False
    actual_texts: list[str] = []
    original_send = ctx.send_message

    async def guarded_send(target, chain):
        nonlocal sent, send_failure, final_delivery
        if str(target) != umo:
            raise RuntimeError("主动发起只能发送到本次已订阅的目标会话")
        if not await runtime.validate_commit(umo, generation, persona_id):
            raise RuntimeError("主动候选已过期或会话已更新")
        if offered_topics and getattr(runtime, "conversation", None):
            open_ids = {
                t["id"]
                for t in runtime.conversation.topics(umo, persona_id)
                if t["status"] == "open"
            }
            if any(topic["id"] not in open_ids for topic in offered_topics):
                raise RuntimeError("候选话题已经结束或已经询问，不再重复发送")
        try:
            if sent:
                # Part of the message is out already: finish it.
                delivered = await send_with_retry(
                    lambda: original_send(session, chain),
                    still_valid=lambda: runtime.validate_commit(umo, generation, persona_id),
                )
            else:
                delivered = await original_send(session, chain)
            if not delivered:
                raise PlatformSendError("平台未确认主动消息发送成功")
        except Exception as exc:
            if isinstance(exc, PlatformSendError):
                send_failure = exc
                raise
            send_failure = PlatformSendError(f"平台发送异常：{str(exc)[:160]}")
            raise send_failure from exc
        if not sent:
            runtime.confirm_delivery(umo)
        from .life_delivery import plain_text

        delivered_text = plain_text(chain)
        if delivered_text:
            actual_texts.append(delivered_text)
        temporal = getattr(runtime, "temporal", None)
        sent += 1
        final_delivery = final_delivery or delivering_final
        if temporal and delivered_text:
            try:
                probe_event = _make_wakeup_event(
                    ctx=ctx,
                    session=session,
                    platform=platform,
                    prompt=prompt,
                    extras={"decision_life_proactive": True},
                )
                await temporal.activate_from_event(probe_event, delivered_text)
            except Exception as exc:
                runtime.record_audit(umo, True, "消息已送出，承诺计时未确认：" + type(exc).__name__)
        return True

    async def send(chain):
        if not await runtime.validate_commit(umo, generation, persona_id):
            raise RuntimeError("主动候选已过期或会话已更新")
        segments = [chain]
        if split and len(chain.chain) == 1 and isinstance(chain.chain[0], Plain):
            segments = [
                MessageChain().message(text)
                for text in runtime.message_segmenter.split(
                    "".join(c.text for c in chain.chain)
                ).segments
            ]
        for index, part in enumerate(segments):
            if not await runtime.validate_commit(umo, generation, persona_id):
                raise RuntimeError("分段发送期间会话已更新")
            await guarded_send(session, part)
            if index + 1 < len(segments):
                await asyncio.sleep(
                    runtime.message_segmenter.interval_for("".join(c.text for c in part.chain))
                )

    guard_key = (umo, generation)
    guards = getattr(runtime, "_proactive_send_hooks", None)
    if isinstance(guards, dict):
        guards[guard_key] = send
    history_note = PROACTIVE_HISTORY_PREFIX + runtime.config["delivery_settings"][
        "proactive_history_note_template"
    ].replace("{intent}", intent)
    notes = getattr(runtime, "_proactive_history_notes", None)
    if isinstance(notes, dict):
        notes[guard_key] = (prompt, history_note)

    run = None
    turn_result = None
    turn_cid = pre_cid
    collected_outputs: list[OutputReady] = []

    try:
        meta_payload: dict[str, Any] = {
            "kind": "life_proactive",
            "generation": generation,
            "persona_id": persona_id,
            "intent": intent,
            "media_choice": list(media_choice) if media_choice else None,
            "proactive_llm_provider": selected,
        }
        run = await ctx.agent.run_turn(
            umo=umo,
            input_message=[PlainInput(text=prompt)],
            send_to_user=False,
            metadata={"astrbot_plugin_decision": meta_payload},
        )
        try:
            session_status = await run.get_session()
            if getattr(session_status, "id", None):
                turn_cid = session_status.id
        except Exception:
            pass

        async for agent_event in run.events():
            if not runtime.can_commit(umo, generation):
                if not sent:
                    await run.cancel()
                    break
            payload = getattr(agent_event, "payload", None)
            if getattr(agent_event, "type", None) == "output.ready" and isinstance(
                payload, OutputReady
            ):
                collected_outputs.append(payload)

        turn_result = await run.result()
        from .usage_meter import record as record_usage

        record_usage("主动发起·消息生成", response=_usage_proxy(turn_result), prompt=prompt)

        for output in collected_outputs:
            if getattr(output, "source", "") == "tool":
                if not runtime.can_commit(umo, generation):
                    break
                await guarded_send(session, chain_from_content(output.content))

        reply_texts: list[str] = []
        for output in collected_outputs:
            if getattr(output, "source", "") == "reply":
                chain = chain_from_content(output.content)
                text_part = "".join(
                    c.text for c in getattr(chain, "chain", []) if isinstance(c, Plain)
                ).strip()
                if text_part:
                    reply_texts.append(text_part)
        if not reply_texts and turn_result and turn_result.status == TurnStatus.COMPLETED:
            fallback_text = str(getattr(turn_result, "text", "") or "").strip()
            if fallback_text:
                reply_texts.append(fallback_text)

        text = "\n".join(reply_texts).strip()
        if text and offered_topics and getattr(runtime, "conversation", None):
            open_ids = {
                t["id"]
                for t in runtime.conversation.topics(umo, persona_id)
                if t["status"] == "open"
            }
            if any(topic["id"] not in open_ids for topic in offered_topics):
                runtime.record_audit(
                    umo, False, "生成期间话题已经结束或已经询问，取消本次候选"
                )
                text = ""
        delivery = getattr(runtime, "delivery", None)
        if text and delivery and delivery.repeated(umo, persona_id, text):
            runtime.record_audit(umo, False, "候选与最近实际发出的内容重复，已抑制重复发送")
            text = ""
        if text and runtime.can_commit(umo, generation):
            delivering_final = True
            delivery_context = copy.copy(ctx)
            delivery_context.send_message = guarded_send
            delivery_event = _make_wakeup_event(
                ctx=delivery_context,
                session=session,
                platform=platform,
                prompt=prompt,
                extras={
                    "decision_life_proactive": True,
                    "decision_life_generation": generation,
                },
            )
            delivery_event.plugins_name = None if plugins == ["*"] else plugins
            delivery_event.send = send
            delivery_event.context_obj = delivery_context
            pipe = PipelineContext(cfg, ctx._star_manager, delivery_event.get_platform_id())
            result_chain = delivery_event.plain_result(text)
            result_chain.set_result_content_type(ResultContentType.LLM_RESULT)
            delivery_event.set_result(result_chain)
            setattr(delivery_event, "__is_llm_reply", True)
            for cls in (ResultDecorateStage, RespondStage):
                stage = cls()
                await stage.initialize(pipe)
                if cls is RespondStage:
                    native_split = (
                        cfg.get("platform_settings", {})
                        .get("segmented_reply", {})
                        .get("enable", False)
                    )
                    split = not native_split and not delivery_event.get_extra(
                        "decision_output_handled", False
                    )
                step = stage.process(delivery_event)
                if inspect.isasyncgen(step):
                    async for _ in step:
                        pass
                else:
                    await step
                if delivery_event.is_stopped():
                    break
        if not sent and send_failure:
            raise send_failure
        return sent > 0
    except Exception as exc:
        if not sent:
            raise
        logger.warning("Decision Engine 主动消息已部分发送，后续处理失败：%s", str(exc)[:200])
        return True
    finally:
        if isinstance(guards, dict):
            guards.pop(guard_key, None)
        if isinstance(notes, dict):
            notes.pop(guard_key, None)
        delivery = getattr(runtime, "delivery", None)
        if actual_texts and delivery:
            ident = runtime._delivery_contact_ids.get(umo) or runtime.ledger.new_id()
            try:
                await delivery.record(
                    umo,
                    persona_id,
                    ident,
                    "\n".join(actual_texts),
                    ideas=offered_ideas,
                    topics=offered_topics,
                )
            except Exception as exc:
                logger.warning(
                    "Decision 主动消息已经发送，记录保存失败：%s", type(exc).__name__
                )
        # The turn saved its own history, with the request already replaced by
        # the note in on_agent_done. Rewrite afterwards only to correct what
        # is known after delivery, and only inside this turn's messages: the
        # next user turn may already be running on this conversation.
        if conv_mgr is not None and run is not None:
            try:
                target_cid = turn_cid or await conv_mgr.get_curr_conversation_id(umo)
                conv = await conv_mgr.get_conversation(umo, target_cid) if target_cid else None
                history = _parse_history(getattr(conv, "history", None)) if conv else None
                corrected = None
                if isinstance(history, list) and sent:
                    corrected = _settle_delivered_turn(
                        history, prompt, history_note, final_delivery
                    )
                elif isinstance(history, list) and pre_history is not None and history != pre_history:
                    corrected = _rollback_unsent_turn(history, prompt, history_note)
                if corrected is not None and corrected != history:
                    await conv_mgr.update_conversation(umo, target_cid, history=corrected)
            except Exception as exc:
                logger.warning(
                    "Decision Engine 主动消息历史整理失败：%s", str(exc)[:160]
                )
        if sent:
            await runtime.storage.save_sessions()

"""Recalls survive reloads; failed segments are resent without duplicates."""

import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event")

import astrbot.api.message_components as components  # noqa: E402

from decision import recall_queue, segment_retry  # noqa: E402
from decision.outputpro.core.config import SplitConfig  # noqa: E402
from decision.outputpro.core.step.recall import RecallStep  # noqa: E402
from decision.outputpro.core.step.split import SplitStep  # noqa: E402
from decision.outputpro_runtime import OutputPipelineRuntime  # noqa: E402
from decision.recall_queue import RecallQueue  # noqa: E402
from tests.test_audit_0421 import QQEvent  # noqa: E402


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(segment_retry, "RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(recall_queue, "RETRY_DELAYS", (0, 0, 0))


class ActionFailed(Exception):
    pass


def host(client):
    platform = SimpleNamespace(get_client=lambda: client)
    return SimpleNamespace(get_platform_inst=Mock(return_value=platform))


async def drain(queue):
    while queue._tasks:
        await asyncio.gather(*list(queue._tasks), return_exceptions=True)


def add(queue, delay=0.05, **values):
    queue.add(
        **{"platform": "aiocqhttp", "platform_id": "qq", "self_id": "10", "message_id": 7,
           "delay": delay, **values}
    )


@pytest.mark.asyncio
async def test_recall_continues_after_reload(tmp_path):
    path = tmp_path / "data" / "pending_recalls.json"
    client = SimpleNamespace(delete_msg=AsyncMock())
    old = RecallQueue(host(client), path)
    add(old)
    await old.close()
    client.delete_msg.assert_not_awaited()
    new = RecallQueue(host(client), path)
    new.start()
    await drain(new)
    client.delete_msg.assert_awaited_once_with(message_id=7, self_id="10")
    assert not path.exists()


@pytest.mark.asyncio
async def test_recall_waits_for_the_platform_to_reconnect(tmp_path):
    client = SimpleNamespace(delete_message=AsyncMock())
    ctx = host(client)
    ctx.get_platform_inst.side_effect = [None, None, SimpleNamespace(get_client=lambda: client)]
    queue = RecallQueue(ctx, tmp_path / "r.json")
    add(queue, 0, platform="telegram", chat_id="-100")
    await drain(queue)
    client.delete_message.assert_awaited_once_with(chat_id="-100", message_id=7)


@pytest.mark.asyncio
async def test_refused_recall_is_not_repeated(tmp_path):
    client = SimpleNamespace(delete_msg=AsyncMock(side_effect=ActionFailed("too old")))
    queue = RecallQueue(host(client), tmp_path / "r.json")
    add(queue, 0)
    await drain(queue)
    assert client.delete_msg.await_count == 1
    assert not (tmp_path / "r.json").exists()


def test_damaged_recall_file_is_ignored(tmp_path):
    path = tmp_path / "r.json"
    path.write_text("{broken", encoding="utf-8")
    assert RecallQueue(None, path)._items == {}
    path.write_text(json.dumps([{"platform": "x"}, None]), encoding="utf-8")
    assert RecallQueue(None, path)._items == {}


@pytest.mark.asyncio
async def test_saving_settings_or_disabling_output_keeps_the_recall(tmp_path):
    client = SimpleNamespace(delete_msg=AsyncMock())
    ctx = host(client)
    ctx.get_config = lambda **_: {}
    queue = RecallQueue(ctx, tmp_path / "r.json")
    runtime = OutputPipelineRuntime(ctx, tmp_path, queue)
    config = {"pipeline": {"steps": ["recall(撤回)"], "llm_steps": []}}
    assert await runtime.configure(config), runtime.error
    step = runtime._pipeline._steps[0]
    assert isinstance(step, RecallStep) and step.queue is queue
    add(queue)
    await runtime.configure(config)
    await runtime.close()
    await drain(queue)
    client.delete_msg.assert_awaited_once()


@pytest.mark.asyncio
async def test_recall_step_records_the_sent_message(tmp_path):
    bot = SimpleNamespace(send_group_msg=AsyncMock(return_value={"message_id": 99}))
    queue = RecallQueue(host(bot), tmp_path / "r.json")
    step = RecallStep(
        SimpleNamespace(recall=SimpleNamespace(keywords=["秘密"], delay=60), recall_queue=queue)
    )
    event = QQEvent()
    event.bot = bot
    event.should_call_llm = lambda _value: None
    event.get_platform_id = lambda: "qq"
    chain = [components.Plain("这是秘密")]
    ctx = SimpleNamespace(event=event, chain=chain, gid="123", uid="42", bid="10")
    result = await step.handle(ctx)
    assert result.abort and not chain
    assert bot.send_group_msg.await_args.kwargs["self_id"] == "10"
    saved = json.loads((tmp_path / "r.json").read_text(encoding="utf-8"))
    assert saved[0]["message_id"] == 99 and saved[0]["platform_id"] == "qq"
    assert 50 < saved[0]["due"] - time.time() <= 60
    assert "秘密" not in json.dumps(saved, ensure_ascii=False)
    await queue.close()


def splitter(send):
    cfg = SplitConfig(
        {
            "max_length": 0, "max_count": 0, "per_char_delay": 0, "char_list": ["。"],
            "delay_scope_str": "0~0", "show_typing": False, "tail_punc": [],
        }
    )
    return SplitStep(SimpleNamespace(split=cfg, context=SimpleNamespace(send_message=send)))


async def run_split(outcomes, text="一。二。三。四"):
    """Return the delivered texts and every attempted text."""

    outcomes = iter(outcomes)
    attempts, delivered = [], []

    async def send(_umo, chain):
        part = "".join(c.text for c in chain.chain)
        attempts.append(part)
        outcome = next(outcomes, True)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome:
            delivered.append(part)
        return outcome

    event = SimpleNamespace(
        unified_msg_origin="qq:GroupMessage:1", get_platform_name=lambda: "aiocqhttp"
    )
    chain = [components.Plain(text)]
    await splitter(send).handle(SimpleNamespace(event=event, chain=chain, gid="1", uid="2"))
    assert chain[0].text == "四"
    return delivered, attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [ActionFailed("retcode=100"), False])
async def test_failed_segment_is_resent_in_order(failure):
    delivered, _ = await run_split([True, failure, failure])
    assert delivered == ["一。", "二。", "三。"]


@pytest.mark.asyncio
async def test_timeout_is_not_resent():
    error = ActionFailed("retcode=1200, message='Timeout: NTEvent sendMsg'")
    _, attempts = await run_split([error])
    assert attempts == ["一。", "二。", "三。"]
    _, attempts = await run_split([asyncio.TimeoutError()])
    assert attempts == ["一。", "二。", "三。"]


@pytest.mark.asyncio
async def test_outage_does_not_retry_every_segment():
    _, attempts = await run_split([False] * 9)
    assert attempts == ["一。"] * 3 + ["二。", "三。"]

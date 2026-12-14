"""Regressions found by the 0.4.21 code audit."""

from __future__ import annotations

import sqlite3
import time
from collections import OrderedDict, deque
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

components = pytest.importorskip("astrbot.core.message.components")
aiocqhttp = pytest.importorskip(
    "astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event"
)

from decision.life_contacts import explicit_feedback  # noqa: E402
from decision.multimodal import preprocess  # noqa: E402
from decision.multimodal.cache import MultimodalCache  # noqa: E402
from decision.multimodal.models import Understanding  # noqa: E402
from decision.multimodal.office import DocumentIndex, _pptx  # noqa: E402
from decision.outputpro.core.config import SplitConfig  # noqa: E402
from decision.outputpro.core.model import OutContext  # noqa: E402
from decision.outputpro.core.step.at import AtStep  # noqa: E402
from decision.outputpro.core.step.block import BlockStep  # noqa: E402
from decision.outputpro.core.step.clean import CleanStep  # noqa: E402
from decision.outputpro.core.step.replace import ReplaceStep  # noqa: E402
from decision.outputpro.core.step.split import SplitStep, TextTokenizer  # noqa: E402
from decision.outputpro.core.step.typo import ChineseTypoGenerator  # noqa: E402
from decision.personal_network.storage import NetworkStorage  # noqa: E402

At, Plain, Reply, Image = (
    components.At,
    components.Plain,
    components.Reply,
    components.Image,
)


class QQEvent(aiocqhttp.AiocqhttpMessageEvent):
    def __init__(self):
        self.message_obj = SimpleNamespace(message_id="m1")

    def get_platform_name(self):
        return "aiocqhttp"

    def get_sender_id(self):
        return "42"

    def get_sender_name(self):
        return "发送者"

    def plain_result(self, text):
        return text

    def set_result(self, result):
        self.result = result


def context(chain, gid="123", names=None, plain="", timestamp=0):
    group = SimpleNamespace(
        msg_queue=deque(["m1"]),
        bot_msgs=deque(maxlen=5),
        last_reply_mark_msg_id=None,
        name_to_qq=OrderedDict(names or {}),
    )
    return OutContext(
        event=QQEvent(),
        chain=chain,
        is_llm=True,
        plain=plain,
        gid=gid,
        uid="42",
        bid="bot",
        group=group,
        timestamp=timestamp,
    )


def text_of(ctx):
    return "".join(c.text for c in ctx.chain if isinstance(c, Plain)).replace("​", "")


def at_step(prob=0.0, at_str=False):
    return AtStep(SimpleNamespace(at=SimpleNamespace(at_str=at_str, at_prob=prob)))


# ------------------------------------------------------------------ @ handling
@pytest.mark.parametrize("gid", ["123", ""])
@pytest.mark.parametrize("prob", [0.0, 1e-12])
async def test_reply_glued_to_an_unknown_name_is_never_swallowed(gid, prob):
    ctx = context([Plain("@小明你在干嘛")], gid=gid)
    await at_step(prob).handle(ctx)
    assert text_of(ctx) == "@小明你在干嘛"


async def test_known_name_glued_to_the_text_becomes_a_real_at():
    ctx = context([Plain("@小明你在干嘛")], names={"小明": "777", "小": "1"})
    await at_step().handle(ctx)
    assert isinstance(ctx.chain[0], At) and str(ctx.chain[0].qq) == "777"
    assert text_of(ctx) == "你在干嘛"


async def test_known_latin_name_does_not_match_inside_a_longer_one():
    ctx = context([Plain("@Tommy hi")], names={"Tom": "777"})
    await at_step().handle(ctx)
    assert not any(isinstance(c, At) for c in ctx.chain)
    assert text_of(ctx) == "@Tommy hi"


async def test_reply_that_is_only_an_at_keeps_the_at():
    ctx = context([Plain("@小明")], names={"小明": "777"})
    await at_step().handle(ctx)
    assert [str(c.qq) for c in ctx.chain if isinstance(c, At)] == ["777"]
    ctx = context([Plain("@小明")], gid="", names={"小明": "777"})
    await at_step().handle(ctx)
    assert text_of(ctx) == "@小明" and not any(isinstance(c, At) for c in ctx.chain)


async def test_bracket_at_still_resolves():
    ctx = context([Plain("[at:小明] 在吗")], names={"小明": "777"})
    await at_step().handle(ctx)
    assert str(ctx.chain[0].qq) == "777" and text_of(ctx) == "在吗"
    ctx = context([Plain("[at:陌生人] 在吗")])
    await at_step().handle(ctx)
    assert text_of(ctx) == "@陌生人 在吗"


# -------------------------------------------------------------- other output steps
async def test_consecutive_image_only_replies_are_not_rereads():
    cfg = SimpleNamespace(timeout=0, block_reread=True, block_words=[""])
    step = BlockStep(SimpleNamespace(block=cfg))
    ctx = context([Image.fromURL("https://media.test/a.png")])
    for _ in range(2):
        assert not (await step.handle(ctx)).abort
    ctx.plain = "重复的话"
    assert not (await step.handle(ctx)).abort
    assert (await step.handle(ctx)).abort


async def test_missing_message_time_is_not_a_timeout():
    cfg = SimpleNamespace(timeout=60, block_reread=False, block_words=[])
    step = BlockStep(SimpleNamespace(block=cfg))
    assert not (await step.handle(context([Plain("a")], plain="a", timestamp=0))).abort
    late = context([Plain("a")], plain="a", timestamp=int(time.time()) - 600)
    assert (await step.handle(late)).abort


async def test_empty_rules_do_not_touch_the_text():
    clean = SimpleNamespace(
        text_threshold=100, bracket=False, parenthesis=False, emotion_tag=False,
        emoji=False, lead=["", "喵"], tail=[""], punctuation="",
    )
    ctx = context([Plain("喵你好")])
    await CleanStep(SimpleNamespace(clean=clean)).handle(ctx)
    assert text_of(ctx) == "你好"
    replace = SimpleNamespace(words=[" 星", "你 我"], default_new_word="*")
    await ReplaceStep(SimpleNamespace(replace=replace)).handle(ctx)
    assert text_of(ctx) == "我好"


def split_config(**values):
    return SplitConfig(
        {
            "max_length": 0, "max_count": 0, "per_char_delay": 0, "char_list": ["。", "，"],
            "delay_scope_str": "0~0", "show_typing": False, "tail_punc": [], **values,
        }
    )


def test_blank_tail_punctuation_does_not_break_the_pipeline():
    assert split_config(tail_punc=[""]).tail_punc_re is None


def test_trailing_at_survives_splitting():
    step = SplitStep(SimpleNamespace(split=split_config(), context=None))
    segments = step._split_chain([Plain("第一句。第二句"), At(qq="9")])
    assert any(isinstance(c, At) for seg in segments for c in seg.components)
    assert len(segments) == 2
    only = step._split_chain([At(qq="9")])
    assert isinstance(only[0].components[0], At)


def test_apostrophe_does_not_stop_splitting():
    cfg = split_config()
    tokenizer = TextTokenizer(cfg.split_re, cfg.split_priority)
    assert [t.text for t in tokenizer.tokenize("don't。好的")] == ["don't。", "好的"]
    # Real quotes still protect their content.
    assert [t.text for t in tokenizer.tokenize("他说'一。二'。好")] == ["他说'一。二'。", "好"]


def test_four_syllable_homophones_return_quickly():
    generator = object.__new__(ChineseTypoGenerator)
    generator.word_min_length, generator.word_max_length, generator.min_freq = 2, 4, 1
    pool = [chr(0x4E00 + i) for i in range(300)]
    word, other = "".join(pool[:4]), "".join(pool[4:8])
    generator.pinyin_dict = {"x": pool}
    generator.word_frequency = {word: 100.0, other: 100.0, "龘龘龘龘": 100.0}
    generator.char_frequency = {}
    generator._get_word_pinyin = lambda w: ["x"] * len(w)
    started = time.monotonic()
    assert [name for name, _ in generator._get_word_homophones(word)] == [other]
    assert time.monotonic() - started < 2


# ------------------------------------------------------------------ contact wording
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("你特别主动，我很喜欢", ""),
        ("别主动找我了", "pause"),
        ("别找我", "pause"),
        ("你最近很少找我", "more"),
        ("怎么这么少联系我", "more"),
        ("少找我一点", "less"),
        ("减少联系吧", "less"),
        ("多找我聊聊", "more"),
    ],
)
def test_explicit_feedback_reads_the_whole_phrase(text, expected):
    assert explicit_feedback(text) == expected


def test_overlapping_long_term_events_keep_the_day_usable(tmp_path, monkeypatch):
    from decision.virtual_life.core.long_term import LongTermTimelineStore

    store = LongTermTimelineStore(tmp_path)
    day = date(2026, 9, 7)
    event = {"weekdays": [day.isoweekday()], "required": True}
    stage = {
        "weekly_rules": [
            {**event, "title": "晨会", "start": "09:00", "end": "10:30"},
            {**event, "title": "课程", "start": "10:00", "end": "11:00"},
            {**event, "title": "午饭", "start": "12:00", "end": "13:00"},
        ]
    }
    monkeypatch.setattr(store, "active_stage", lambda persona, target: stage)
    assert [e["title"] for e in store.expand_day("p", day)["fixed_events"]] == ["晨会", "午饭"]


# ---------------------------------------------------------------- personal network
@pytest.fixture
def storage(tmp_path):
    value = NetworkStorage(tmp_path / "network.sqlite3")
    yield value
    value.close()


def test_null_fields_keep_what_is_stored(storage):
    person = {"ref": "a", "name": "小明", "bio": "同学", "facts": ["养猫"], "aliases": ["明"]}
    relation = {"source": "persona", "target": "a", "type": "朋友", "strength": 60,
                "status": "active", "description": "高中认识"}
    ident = storage.upsert_batch("p", [person], [relation])["refs"]["a"]
    storage.upsert_batch(
        "p",
        [{"id": ident, "bio": None, "personality": None, "facts": None, "aliases": None}],
        [{"source": "persona", "target": ident, "type": "朋友", "strength": None}],
    )
    data = storage.get_network("p")
    stored = next(c for c in data["characters"] if c["id"] == ident)
    assert (stored["name"], stored["bio"], stored["personality"]) == ("小明", "同学", "")
    assert stored["facts"] == ["养猫"] and stored["alias_usages"][0]["alias"] == "明"
    assert data["relationships"][0]["strength"] == 60
    assert data["relationships"][0]["description"] == "高中认识"


def test_editing_into_a_duplicate_relationship_is_a_clear_error(storage):
    base = {"source": "persona", "target": "a", "strength": 1}
    result = storage.upsert_batch(
        "p", [{"ref": "a", "name": "小明"}], [{**base, "type": "朋友"}, {**base, "type": "同事"}]
    )
    target, second = result["refs"]["a"], result["relationship_ids"][1]
    with pytest.raises(ValueError) as error:
        storage.upsert_batch(
            "p", [], [{"id": second, "source": "persona", "target": target, "type": "朋友"}]
        )
    assert not isinstance(error.value, sqlite3.Error)


def test_context_keeps_the_person_being_talked_about(storage):
    people = [{"ref": f"n{i}", "name": f"甲{i}"} for i in range(5)]
    people.append({"ref": "z", "name": "赵六", "bio": "重点人物"})
    relations = [
        {"source": "z", "target": f"n{i}", "type": "同事", "strength": 1} for i in range(5)
    ]
    storage.upsert_batch("p", people, relations)
    text = storage.build_context(
        "p", ["赵六最近怎样"], max_characters=2, max_relationships=10, max_chars=4000
    )
    assert "重点人物" in text


# --------------------------------------------------------------------- multimodal
async def test_failed_understanding_is_forgotten_quickly(tmp_path):
    cache = MultimodalCache(tmp_path / "cache.json")
    failed = Understanding(key="f", kind="image", umo="u", summary="", error="超时")
    good = Understanding(key="g", kind="image", umo="u", summary="猫")
    await cache.put(failed)
    await cache.put(good)
    assert failed.expires_at - failed.created_at <= 180
    assert good.expires_at - good.created_at == 12 * 3600


class Settings(dict):
    def int(self, key):
        return int(self.get(key, 0))

    def bool(self, key):
        return bool(self.get(key, False))


def test_phone_mpo_photo_is_a_still_image(tmp_path):
    from PIL import Image as Pil

    path = tmp_path / "photo.jpg"
    frames = [Pil.new("RGB", (64, 48), color) for color in ("red", "blue")]
    frames[0].save(path, "MPO", save_all=True, append_images=frames[1:])
    with Pil.open(path) as probe:
        assert probe.format == "MPO" and probe.n_frames == 2
    prepared = preprocess.prepare_image(
        path, Settings(mm_gif_max_frames=4, mm_gif_max_pixels=10**7), tmp_path
    )
    assert prepared.images == [str(path)]


@pytest.mark.parametrize("encoding", ["utf-8", "utf-8-sig", "utf-16", "utf-32", "gb18030"])
def test_text_file_encodings(tmp_path, encoding):
    path = tmp_path / "a.txt"
    path.write_bytes("你好，文件内容".encode(encoding))
    assert preprocess._read_text_file(path, 100) == "你好，文件内容"


async def test_audio_format_follows_the_openai_gateway(tmp_path, monkeypatch):
    from pathlib import Path

    async def probe(path):
        return {"duration": 3}

    async def command(cmd, **kwargs):
        Path(cmd[-1]).write_bytes(b"x")
        return 0, b"", b""

    monkeypatch.setattr(preprocess, "probe_audio", probe)
    monkeypatch.setattr(preprocess, "run_command", command)
    path = tmp_path / "a.m4a"
    path.write_bytes(b"data")
    plain = await preprocess.prepare_audio(path, Settings(), tmp_path)
    assert plain.audio == [str(path)]
    gateway = await preprocess.prepare_audio(
        path, Settings(mm_gateway_openai_stream=True), tmp_path
    )
    assert gateway.audio[0].endswith(".mp3")


async def test_qq_silk_voice_is_decoded(tmp_path):
    pysilk = pytest.importorskip("pysilk")
    import io

    pcm, silk = io.BytesIO(b"\x00\x00" * 24000), io.BytesIO()
    pysilk.encode(pcm, silk, 24000, 24000)
    path = tmp_path / "voice.amr"
    path.write_bytes(silk.getvalue())
    if not preprocess.tooling_status()["ffprobe"]:
        pytest.skip("ffprobe missing")
    prepared = await preprocess.prepare_audio(path, Settings(), tmp_path)
    assert prepared.audio[0].endswith(".wav")
    with open(prepared.audio[0], "rb") as stream:
        assert stream.read(4) == b"RIFF"


def test_document_selector_prefers_the_exact_section():
    index = DocumentIndex(kind="docx")
    for label in ("章节 1", "章节 12", "章节 12 表格"):
        index.blocks.append({"label": label, "title": "", "text": label})
    assert [b["label"] for b in index.select("章节 12")] == ["章节 12", "章节 12 表格"]
    assert [b["label"] for b in index.select("章节 1")] == ["章节 1"]


def test_pptx_chart_keeps_title_and_group_text_is_read(tmp_path):
    pptx = pytest.importorskip("pptx")
    from pptx.chart.data import CategoryChartData
    from pptx.enum.chart import XL_CHART_TYPE
    from pptx.util import Inches

    deck = pptx.Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[5])
    slide.shapes.title.text = "季度总结"
    group = slide.shapes.add_group_shape()
    box = group.shapes.add_textbox(0, 0, Inches(1), Inches(1))
    box.text_frame.text = "组合里的文字"
    data = CategoryChartData()
    data.categories = ["一月"]
    data.add_series("销量", (3,))
    slide.shapes.add_chart(
        XL_CHART_TYPE.COLUMN_CLUSTERED, 0, 0, Inches(2), Inches(2), data
    )
    path = tmp_path / "a.pptx"
    deck.save(path)
    block = _pptx(path, 4000).blocks[0]
    assert block["title"] == "季度总结"
    assert "组合里的文字" in block["text"] and "销量" in block["text"]


async def test_long_result_is_trimmed_and_still_injected(tmp_path):
    from decision.multimodal.runtime import MultimodalRuntime

    item = Understanding(key="k", kind="file", umo="u", summary="长" * 5000, name="报告.docx")
    captured = []
    runtime = SimpleNamespace(
        _settings=Settings(mm_enabled=True, mm_inject_max_chars=400),
        _append_text=lambda req, text: captured.append(text),
    )

    async def collect(*args, **kwargs):
        return [item]

    runtime.collect_for_event = collect
    added = await MultimodalRuntime.inject(runtime, None, None, [])
    assert added and "报告.docx" in captured[0] and captured[0].count("长") > 300
    assert len(captured[0].split("\n", 1)[1]) <= 400


# ---------------------------------------------------------------------- reply delay
async def test_abandoned_delay_batch_stops_collecting_messages():
    from decision.virtual_life.core.reply_delay import (
        DelayDecision,
        QueuedMessage,
        ReplyDelayCoordinator,
    )

    now = datetime(2026, 12, 14, 12)
    message = QueuedMessage(
        received_at=now, sender_id="1", sender_name="a", prompt="hi",
        image_urls=(), audio_urls=(), temporary_files=(),
    )
    decision = DelayDecision(600, 600, "low", "", "")
    coordinator = ReplyDelayCoordinator()
    batch, primary = await coordinator.enqueue("u", message, decision)
    assert primary
    await coordinator.discard(batch)
    _, primary = await coordinator.enqueue("u", message, decision)
    assert primary and now + timedelta(seconds=600) == batch.deadline

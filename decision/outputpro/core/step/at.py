import random
import re

from astrbot.core.message.components import (
    At,
    BaseMessageComponent,
    Plain,
    Reply,
)

from ..config import PluginConfig
from ..model import OutContext, StepName, StepResult
from .base import BaseStep


class AtStep(BaseStep):
    name = StepName.AT
    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.cfg = config.at

        self.at_head_regex = re.compile(
            r"^\s*(?:"
            r"\[at[:：]\s*(\d+)\]"
            r"|\[at[:：]\s*([^\]]+)\]"
            r"|@(\d{5,12})"
            # Chinese has no spaces, so an unknown name only counts when it
            # clearly ends; otherwise "@小明你在干嘛" would be one long name.
            r"|@([\u4e00-\u9fa5\w-]{2,20})(?=[\s,，:：、。！!？?~～]|$)"
            r")\s*",
            re.IGNORECASE,
        )

    # -------------------------
    # 基础判断
    # -------------------------
    def _match_head(self, text: str, names) -> tuple[str | None, str | None, int] | None:
        """识别开头的假 at，返回 (qq, 昵称, 结束位置)；群里出现过的昵称优先按最长匹配"""
        stripped = text.lstrip()
        if stripped.startswith("@") and names:
            offset = len(text) - len(stripped) + 1
            rest = text[offset:]
            known = max(
                (
                    name
                    for name in names
                    if name
                    and rest.startswith(name)
                    # "@Tom" must not match inside "@Tommy".
                    and not (
                        name[-1].isascii()
                        and name[-1].isalnum()
                        and rest[len(name) : len(name) + 1].isascii()
                        and rest[len(name) : len(name) + 1].isalnum()
                    )
                ),
                key=len,
                default=None,
            )
            if known:
                end = offset + len(known)
                while end < len(text) and text[end].isspace():
                    end += 1
                return str(names[known]), known, end

        m = self.at_head_regex.match(text)
        if not m:
            return None
        qq = m.group(1) or m.group(3)
        nickname = m.group(2) or m.group(4)
        if not qq and nickname:
            qq = names.get(nickname)
        return qq, nickname, m.end()

    def _has_at(self, chain: list[BaseMessageComponent], names) -> bool:
        for seg in chain:
            if isinstance(seg, At):
                return True
            if isinstance(seg, Plain) and self._match_head(seg.text, names):
                return True
        return False

    def _insert_at(self, chain, qq, nickname=None):
        for i, seg in enumerate(chain):
            if not isinstance(seg, Plain):
                continue

            if (self.cfg.at_str or not qq) and nickname:
                # 原地修改
                seg.text = f"@{nickname} " + seg.text
            elif qq:
                # 真 At：插在 Plain 前
                chain.insert(i, At(qq=qq))
                chain.insert(i + 1, Plain("\u200b"))
            return
        if qq:
            # 正文只有一个 at：没有可依附的文本，直接补上
            chain.append(At(qq=qq))

    # -------------------------
    # 假 at 解析（只读）
    # -------------------------
    def _parse_fake_at(self, ctx: OutContext):
        """
        只识别，不修改
        """
        for idx, seg in enumerate(ctx.chain):
            if not isinstance(seg, Plain) or not seg.text:
                continue

            found = self._match_head(seg.text, ctx.group.name_to_qq)
            if not found:
                return None, None, None

            qq, nickname, _ = found
            return idx, qq, nickname

        return None, None, None

    # -------------------------
    # 应用假 at（真正修改）
    # -------------------------
    def _apply_fake_at(self, chain, idx, qq, nickname, names):
        if idx is None:
            return

        seg = chain[idx]
        if not isinstance(seg, Plain):
            return

        if not qq and seg.text.lstrip().startswith("@"):
            return  # 群里没见过这个昵称，无法转成真 at，保留原文

        # 删除假 at 前缀
        found = self._match_head(seg.text, names)
        rest = seg.text[found[2] :] if found else seg.text
        if not qq and not rest:
            seg.text = f"@{nickname}"
            return
        seg.text = rest

        if not seg.text:
            chain.pop(idx)

        self._insert_at(
            chain,
            qq=qq,
            nickname=nickname,
        )

    # -------------------------
    # 清除所有 at（真 At 与开头的假 at 文本）
    # -------------------------
    def _strip_ats(self, chain, names) -> str:
        new_chain = []
        removed_at = ""

        for c in chain:
            if isinstance(c, At):
                removed_at = f"@{c.name or c.qq}"
                continue

            if isinstance(c, Plain):
                found = self._match_head(c.text, names)
                if found:
                    qq, nickname, end = found
                    removed_at = f"@{nickname or qq}"
                    c.text = c.text[end:].strip()
                if not c.text.replace("\u200b", "").strip():
                    continue

            new_chain.append(c)

        if removed_at and all(isinstance(c, Reply) for c in new_chain):
            # 整条回复只有一个 at：留下文字，不能变成空消息
            new_chain.append(Plain(removed_at))

        chain[:] = new_chain
        return removed_at

    # -------------------------
    # 主入口
    # -------------------------
    async def handle(self, ctx: OutContext) -> StepResult:
        names = ctx.group.name_to_qq

        # ===== 0. 私聊不支持 @：去掉所有 at，不再插入 =====
        if not ctx.gid:
            if self._has_at(ctx.chain, names):
                removed = self._strip_ats(ctx.chain, names)
                return StepResult(msg=f"私聊不支持艾特，已移除{removed}")
            return StepResult()

        # ===== 1. 假艾特解析 =====
        idx, qq, nickname = self._parse_fake_at(ctx)
        self._apply_fake_at(ctx.chain, idx, qq, nickname, names)

        # ===== 2. 智能艾特 =====
        if not (
            self.cfg.at_prob > 0
            and all(isinstance(c, Plain | At | Reply) for c in ctx.chain)
        ):
            return StepResult()

        has_at = self._has_at(ctx.chain, names)
        hit = random.random() < self.cfg.at_prob

        # 命中 → 必须有 at
        if hit and not has_at and ctx.chain and isinstance(ctx.chain[0], Plain):
            name = ctx.event.get_sender_name()
            self._insert_at(
                ctx.chain,
                qq=ctx.uid,
                nickname=name,
            )
            return StepResult(msg=f"已插入组件@{name}({ctx.uid})")

        # 未命中 → 清除所有 at
        elif not hit and has_at:
            return StepResult(msg=self._strip_ats(ctx.chain, names))

        return StepResult()

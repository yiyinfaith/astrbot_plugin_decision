from astrbot.api import logger
from astrbot.core.message.components import (
    At,
    AtAll,
    BaseMessageComponent,
    Face,
    Forward,
    Image,
    Nodes,
    Plain,
    Reply,
    Video,
)
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
    AiocqhttpMessageEvent,
)

from ..config import PluginConfig
from ..model import OutContext, StepName, StepResult
from .base import BaseStep


class RecallStep(BaseStep):
    name = StepName.RECALL

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.cfg = config.recall
        # Owned by the plugin: rebuilding or disabling this pipeline must not
        # drop a recall that was already promised.
        self.queue = config.recall_queue

    def _is_recall(self, chain: list[BaseMessageComponent]) -> bool:
        """判断消息是否需撤回，并返回原因"""
        for seg in chain:
            if isinstance(seg, Plain):
                for word in self.cfg.keywords:
                    if word and word in seg.text:
                        logger.debug(f"包含敏感关键词：{word}")
                        return True
        return False

    def _is_tg_platform(self, event: AstrMessageEvent) -> bool:
        return str(event.get_platform_name() or "") == "telegram"

    def _tg_chat_target(self, event: AstrMessageEvent) -> tuple[str, str | None]:
        chat_id = event.get_group_id() or event.get_sender_id()
        chat_id = str(chat_id)
        message_thread_id = None
        if "#" in chat_id:
            chat_id, message_thread_id = chat_id.split("#", 1)
        return chat_id, message_thread_id

    def _chain_plain_text(self, chain: list[BaseMessageComponent]) -> str:
        return "".join(seg.text for seg in chain if isinstance(seg, Plain)).strip()

    async def handle(self, ctx: OutContext) -> StepResult:
        """对外接口：发消息并撤回"""
        if isinstance(ctx.event, AiocqhttpMessageEvent) and any(
            isinstance(
                seg,
                Plain | Image | Video | Face | At | AtAll | Forward | Reply | Nodes,
            )
            for seg in ctx.chain
        ):
            if self._is_recall(ctx.chain):
                ctx.event.should_call_llm(True)
                obmsg = await ctx.event._parse_onebot_json(
                    MessageChain(chain=ctx.chain)
                )
                client = ctx.event.bot
                routing = {"self_id": ctx.bid} if ctx.bid else {}

                send_result = None
                if ctx.gid:
                    send_result = await client.send_group_msg(
                        group_id=int(ctx.gid), message=obmsg, **routing
                    )
                elif ctx.uid:
                    send_result = await client.send_private_msg(
                        user_id=int(ctx.uid), message=obmsg, **routing
                    )

                if send_result and (message_id := send_result.get("message_id")):
                    self.queue.add(
                        platform="aiocqhttp",
                        platform_id=ctx.event.get_platform_id(),
                        self_id=ctx.bid,
                        message_id=int(message_id),
                        delay=self.cfg.delay,
                    )

                ctx.chain.clear()
                return StepResult(
                    abort=True,
                    msg=f"已启动撤回任务，将在 {self.cfg.delay} 秒后撤回消息"
                )

        if self._is_tg_platform(ctx.event) and self._is_recall(ctx.chain):
            try:
                from telegram.ext import ExtBot

                tg_bot = getattr(ctx.event, "client", None)
                if not tg_bot or not isinstance(tg_bot, ExtBot):
                    return StepResult()

                text = self._chain_plain_text(ctx.chain)
                if not text:
                    return StepResult()

                chat_id, message_thread_id = self._tg_chat_target(ctx.event)
                payload = {"chat_id": chat_id, "text": text, "parse_mode": None}
                if message_thread_id:
                    payload["message_thread_id"] = message_thread_id
                sent = await tg_bot.send_message(**payload)

                self.queue.add(
                    platform="telegram",
                    platform_id=ctx.event.get_platform_id(),
                    chat_id=chat_id,
                    message_id=int(sent.message_id),
                    delay=self.cfg.delay,
                )

                ctx.event.stop_event()
                ctx.chain.clear()
                return StepResult(
                    abort=True,
                    msg=f"已启动 Telegram 撤回任务，将在 {self.cfg.delay} 秒后撤回消息"
                )
            except Exception as e:
                return StepResult(ok=False, msg=str(e))

        return StepResult()

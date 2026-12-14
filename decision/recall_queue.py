"""Scheduled message recalls that survive reloads, setting changes and restarts.

A recall is a promise made when the message was sent, so it belongs to the plugin
and not to the output pipeline: the pipeline is rebuilt on every settings save.
Only platform and message IDs are stored, never message text.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

from astrbot.api import logger

# After a restart the platform may need a while to reconnect.
RETRY_DELAYS = (5, 10, 20, 40, 60, 120)
# The platform answered and refused: too old, already recalled, no permission.
_REFUSED = {"ActionFailed", "BadRequest", "Forbidden"}


class RecallQueue:
    def __init__(self, context: Any, path: Path) -> None:
        self.context = context
        self.path = Path(path)
        self._tasks: set[asyncio.Task] = set()
        self._items: dict[str, dict[str, Any]] = self._load()

    def _load(self) -> dict[str, dict[str, Any]]:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.warning(f"[Recall] 读取待撤回记录失败: {exc}")
            return {}
        items: dict[str, dict[str, Any]] = {}
        for item in raw if isinstance(raw, list) else []:
            try:
                items[uuid.uuid4().hex] = {
                    "platform": str(item["platform"]),
                    "platform_id": str(item["platform_id"]),
                    "self_id": str(item["self_id"]),
                    "chat_id": str(item["chat_id"]),
                    "message_id": int(item["message_id"]),
                    "due": float(item["due"]),
                }
            except (KeyError, TypeError, ValueError):
                continue
        return items

    def _save(self) -> None:
        try:
            if not self._items:
                self.path.unlink(missing_ok=True)
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(list(self._items.values())), encoding="utf-8")
            os.replace(temporary, self.path)
        except OSError as exc:
            logger.warning(f"[Recall] 保存待撤回记录失败: {exc}")

    def start(self) -> None:
        """Resume the recalls left over from before a reload or restart."""

        for key in list(self._items):
            self._spawn(key)

    def add(
        self,
        *,
        platform: str,
        platform_id: str,
        message_id: int,
        delay: float,
        self_id: str = "",
        chat_id: str = "",
    ) -> None:
        key = uuid.uuid4().hex
        self._items[key] = {
            "platform": platform,
            "platform_id": str(platform_id),
            "self_id": str(self_id or ""),
            "chat_id": str(chat_id or ""),
            "message_id": int(message_id),
            "due": time.time() + max(0.0, float(delay)),
        }
        self._save()
        self._spawn(key)

    async def close(self) -> None:
        """Stop the timers; unfinished recalls stay on disk for the next start."""

        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _spawn(self, key: str) -> None:
        task = asyncio.create_task(self._run(key))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run(self, key: str) -> None:
        item = self._items[key]
        await asyncio.sleep(max(0.0, item["due"] - time.time()))
        error: Exception | None = None
        for wait in (0, *RETRY_DELAYS):
            if wait:
                await asyncio.sleep(wait)
            try:
                await self._delete(item)
                error = None
                break
            except Exception as exc:
                error = exc
                if type(exc).__name__ in _REFUSED:
                    break
        if error is None:
            logger.debug(f"已自动撤回消息: {item['message_id']}")
        else:
            logger.error(f"撤回消息失败: {str(error) or type(error).__name__}")
        self._items.pop(key, None)
        self._save()

    async def _delete(self, item: dict[str, Any]) -> None:
        # Look the client up each time: the adapter may have been restarted.
        platform = self.context.get_platform_inst(item["platform_id"])
        if platform is None:
            raise RuntimeError(f"平台 {item['platform_id']} 未连接")
        client = platform.get_client()
        if item["platform"] == "telegram":
            await client.delete_message(
                chat_id=item["chat_id"], message_id=item["message_id"]
            )
            return
        # Outside an event handler OneBot needs the account to pick a connection.
        routing = {"self_id": item["self_id"]} if item["self_id"] else {}
        await client.delete_msg(message_id=item["message_id"], **routing)

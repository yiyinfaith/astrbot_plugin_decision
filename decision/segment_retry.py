"""Resend one segment of a split message when it definitely was not delivered."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from astrbot.api import logger

RETRY_DELAYS = (1.0, 3.0)
_UNCERTAIN_TYPES = {"NetworkError", "ReadTimeout", "ServerDisconnectedError", "RemoteProtocolError"}


def maybe_delivered(exc: BaseException) -> bool:
    """A timeout says nothing about delivery; resending could post it twice."""

    if isinstance(exc, TimeoutError) or type(exc).__name__ in _UNCERTAIN_TYPES:
        return True
    text = f"{type(exc).__name__} {exc}".lower()
    return "timeout" in text or "timed out" in text or "timedout" in text or "超时" in text


async def send_with_retry(
    send: Callable[[], Awaitable[Any]],
    *,
    still_valid: Callable[[], Awaitable[bool]] | None = None,
) -> Any:
    """Call ``send`` until it succeeds, is refused for good, or may have arrived.

    Returns the last result (``False`` when the platform is unavailable) or raises the
    last error.  ``still_valid`` is asked before each resend.
    """

    for delay in (*RETRY_DELAYS, None):
        try:
            result = await send()
            if result is not False or delay is None:
                return result
            reason = "平台未连接"
        except Exception as exc:
            if delay is None or maybe_delivered(exc):
                raise
            reason = str(exc)[:160] or type(exc).__name__
            failure: Exception | None = exc
        else:
            failure = None
        logger.warning(f"[分段] 发送失败，{delay:g} 秒后补发: {reason}")
        await asyncio.sleep(delay)
        if still_valid is not None and not await still_valid():
            if failure is not None:
                raise failure
            return result
    return None  # pragma: no cover - the loop always returns or raises

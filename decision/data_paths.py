"""Persistent data locations and one-time moves out of ``data/config``."""

from __future__ import annotations

import shutil
from pathlib import Path

from astrbot.api import logger


def move_legacy(source: Path, target: Path) -> None:
    """Move ``source`` to ``target`` once; never overwrite newer data."""

    try:
        if not source.exists() or target.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(source), str(target))
        logger.info(f"[Decision] 已迁移数据 {source} -> {target}")
    except OSError as exc:
        logger.warning(f"[Decision] 迁移数据失败 {source}: {exc}")

"""Legacy helpers removed. Kept as a compatibility shim."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def update() -> None:
    """Remote self-update is disabled for security."""
    logger.warning("Tensorader.etc.update() is disabled; manage releases via package installs.")
    return None


def isnew(_ss58: str) -> bool:
    """Deprecated Investing strat-file watcher."""
    return False

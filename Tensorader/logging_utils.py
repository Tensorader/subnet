"""Stdlib logging helpers (bittensor.logging was removed in v11)."""

from __future__ import annotations

import logging
import sys


def setup_logging(level: int = logging.INFO) -> logging.Logger:
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(
            logging.Formatter("%(asctime)s | %(levelname)-7s | %(name)s | %(message)s")
        )
        root.addHandler(handler)
    root.setLevel(level)
    logger = logging.getLogger("tensorader")
    logger.setLevel(level)
    return logger


log = logging.getLogger("tensorader")

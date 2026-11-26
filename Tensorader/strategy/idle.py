from __future__ import annotations

from Tensorader.strategy.base import PositionIntent


class IdleStrategy:
    """Default safe strategy: never opens positions."""

    name = "idle"

    def next_intents(self, context: dict) -> list[PositionIntent]:
        return []

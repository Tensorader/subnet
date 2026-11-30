from __future__ import annotations

import logging
from decimal import Decimal, ROUND_DOWN

from Tensorader.strategy.base import PositionIntent
from Tensorader.strategy.prices import fetch_binance_price

logger = logging.getLogger(__name__)


class DemoLimitStrategy:
    """
    Demo strategy: opens one BTC long at the current Binance mid price.

    Leverage 2x, take-profit +5%, stop-loss -2%. Opens only once when the miner
    has no open positions.
    """

    name = "demo_limit"

    def __init__(
        self,
        size: str = "0.05",
        leverage: int = 2,
        take_profit_pct: float = 0.05,
        stop_loss_pct: float = 0.02,
        pair: str = "BTCUSDT",
    ):
        self.size = size
        self.leverage = leverage
        self.take_profit_pct = take_profit_pct
        self.stop_loss_pct = stop_loss_pct
        self.pair = pair
        self._opened = False

    def next_intents(self, context: dict) -> list[PositionIntent]:
        if self._opened or context.get("open_position_count", 0) > 0:
            return []

        try:
            price = Decimal(fetch_binance_price(self.pair))
        except Exception as exc:  # noqa: BLE001
            logger.warning("demo_limit skipped tick, no price for %s: %s", self.pair, exc)
            return []
        take_profit = (price * (Decimal("1") + Decimal(str(self.take_profit_pct)))).quantize(
            Decimal("0.00000001"), rounding=ROUND_DOWN
        )
        stop_loss = (price * (Decimal("1") - Decimal(str(self.stop_loss_pct)))).quantize(
            Decimal("0.00000001"), rounding=ROUND_DOWN
        )
        return [
            PositionIntent(
                client_order_id=f"demo-{context.get('hotkey', 'miner')[:8]}",
                action="open",
                pair=self.pair,
                side="short",
                size=self.size,
                limit_price=f"{price:.8f}",
                take_profit=f"{take_profit:.8f}",
                stop_loss=f"{stop_loss:.8f}",
                leverage=self.leverage,
            )
        ]

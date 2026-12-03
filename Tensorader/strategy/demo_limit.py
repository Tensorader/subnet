from __future__ import annotations

import logging
import uuid
from decimal import Decimal, ROUND_DOWN

from Tensorader.const import STOP_LOSS_DEFAULT_PCT
from Tensorader.strategy.base import PositionIntent, stop_loss_price
from Tensorader.strategy.prices import fetch_binance_price

logger = logging.getLogger(__name__)


class DemoLimitStrategy:
    """
    Demo strategy: opens one BTC long at the current Binance mid price.

    Leverage 2x, take-profit +5%, stop-loss -5% (allowed range 2%–10%). Opens only once when the miner
    has no open positions.
    """

    name = "demo_limit"

    def __init__(
        self,
        size: str = "0.05",
        leverage: int = 2,
        take_profit_pct: float = 0.05,
        stop_loss_pct: float = STOP_LOSS_DEFAULT_PCT,
        pair: str = "BTCUSDT",
    ):
        self.size = size
        self.leverage = leverage
        self.take_profit_pct = take_profit_pct
        stop_loss_price("long", "1", stop_loss_pct)  # fail at startup if outside 2%–10%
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
        stop_loss = stop_loss_price("long", str(price), self.stop_loss_pct)
        return [
            PositionIntent(
                # The API rejects any client_order_id this account has used before,
                # so every new open needs a fresh one (max 64 chars).
                client_order_id=f"demo-{context.get('hotkey', 'miner')[:8]}-{uuid.uuid4().hex[:16]}",
                action="open",
                pair=self.pair,
                side="long",
                size=self.size,
                limit_price=f"{price:.8f}",
                take_profit=f"{take_profit:.8f}",
                stop_loss=stop_loss,
                leverage=self.leverage,
            )
        ]

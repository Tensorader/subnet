from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from typing import Optional, Protocol, runtime_checkable

from Tensorader.const import STOP_LOSS_DEFAULT_PCT, STOP_LOSS_MAX_PCT, STOP_LOSS_MIN_PCT

_PRICE_STEP = Decimal("0.00000001")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def stop_loss_price(side: str, limit_price: str, pct: float = STOP_LOSS_DEFAULT_PCT) -> str:
    """
    Stop-loss price ``pct`` away from ``limit_price`` (below for long, above for short).

    ``pct`` must be within [STOP_LOSS_MIN_PCT, STOP_LOSS_MAX_PCT]. Rounding moves the
    price away from the limit so the distance never falls under ``pct``.
    """
    pct_d = Decimal(str(pct))
    if not (Decimal(str(STOP_LOSS_MIN_PCT)) <= pct_d <= Decimal(str(STOP_LOSS_MAX_PCT))):
        raise ValueError(
            f"stop-loss pct must be between {STOP_LOSS_MIN_PCT:.0%} and {STOP_LOSS_MAX_PCT:.0%}, got {pct}"
        )
    limit = Decimal(str(limit_price))
    if side == "long":
        price = (limit * (1 - pct_d)).quantize(_PRICE_STEP, rounding=ROUND_DOWN)
    elif side == "short":
        price = (limit * (1 + pct_d)).quantize(_PRICE_STEP, rounding=ROUND_UP)
    else:
        raise ValueError(f"side must be long or short, got {side!r}")
    return f"{price:.8f}"


def check_stop_loss(side: str, limit_price: str, stop_loss: str) -> None:
    """Raise ValueError when stop_loss is on the wrong side or outside the allowed band."""
    limit = Decimal(str(limit_price))
    sl = Decimal(str(stop_loss))
    if limit <= 0:
        raise ValueError("limit_price must be positive")
    if side == "long" and not sl < limit:
        raise ValueError("stop_loss must be below limit_price for long")
    if side == "short" and not sl > limit:
        raise ValueError("stop_loss must be above limit_price for short")
    distance = abs(limit - sl) / limit
    if not (Decimal(str(STOP_LOSS_MIN_PCT)) <= distance <= Decimal(str(STOP_LOSS_MAX_PCT))):
        raise ValueError(
            f"stop_loss {stop_loss} is {distance:.2%} from limit_price {limit_price}; "
            f"it must be between {STOP_LOSS_MIN_PCT:.0%} and {STOP_LOSS_MAX_PCT:.0%}"
        )


@dataclass
class PositionIntent:
    """
    Miner-local intent; the API client turns this into a PositionRequest.

    Open intents must carry a stop-loss 2%–10% from limit_price. When
    ``stop_loss`` is left empty, ``to_request`` sets it 5% away.
    """

    client_order_id: str
    action: str  # open | close | cancel
    pair: str
    side: Optional[str] = None
    size: Optional[str] = None
    limit_price: Optional[str] = None
    take_profit: Optional[str] = None
    stop_loss: Optional[str] = None
    leverage: Optional[int] = None
    order_id: Optional[str] = None
    position_id: Optional[str] = None

    def to_request(self) -> dict:
        body = {
            "client_order_id": self.client_order_id,
            "action": self.action,
            "pair": self.pair,
            "order_type": "limit",
            "created_at": utc_now(),
        }
        if self.action == "open":
            body.update(
                {
                    "side": self.side,
                    "size": self.size,
                    "limit_price": self.limit_price,
                    "leverage": self.leverage,
                }
            )
            if self.take_profit:
                body["take_profit"] = self.take_profit
            stop_loss = self.stop_loss or stop_loss_price(self.side, self.limit_price)
            check_stop_loss(self.side, self.limit_price, stop_loss)
            body["stop_loss"] = stop_loss
        elif self.action == "cancel":
            body["order_id"] = self.order_id or self.position_id
        else:
            body["position_id"] = self.position_id or self.order_id
        return body


@runtime_checkable
class Strategy(Protocol):
    """Pluggable miner strategy. Return zero or more intents per tick."""

    name: str

    def next_intents(self, context: dict) -> list[PositionIntent]:
        ...

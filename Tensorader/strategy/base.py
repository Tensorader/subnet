from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, Protocol, runtime_checkable


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class PositionIntent:
    """Miner-local intent; the API client turns this into a PositionRequest."""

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
            if self.stop_loss:
                body["stop_loss"] = self.stop_loss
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

"""Liveness / challenge schema.

Bittensor 11 removed Synapse. HealthChallenge is a plain dataclass kept for
local tooling and tests — live scoring does not use peer-to-peer synapse traffic.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any, Optional


@dataclass
class HealthChallenge:
    challenge_id: str = ""
    api_base_hint: Optional[str] = None
    miner_hotkey: Optional[str] = None
    api_reachable: Optional[bool] = None
    # True when the hotkey is on the subnet metagraph (API syncs miners from chain).
    on_metagraph: Optional[bool] = None
    open_position_count: Optional[int] = None
    strategy_name: Optional[str] = None
    detail: Optional[str] = None

    def deserialize(self) -> dict[str, Any]:
        return {
            "challenge_id": self.challenge_id,
            "miner_hotkey": self.miner_hotkey,
            "api_reachable": self.api_reachable,
            "on_metagraph": self.on_metagraph,
            "open_position_count": self.open_position_count,
            "strategy_name": self.strategy_name,
            "detail": self.detail,
        }

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

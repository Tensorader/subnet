"""Local JSON record of orders and positions this miner manages.

Each successful API response is stored under one operation:

- ``add`` — an open command was accepted
- ``update`` — a later read showed a fill or another non-terminal change
- ``delete`` — a close or cancel was accepted, or the order reached a terminal status
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

OPS = ("add", "update", "delete")
TERMINAL_STATUSES = frozenset({"closed", "cancelled", "liquidated"})


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _as_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _empty() -> dict[str, dict[str, Any]]:
    return {op: {} for op in OPS}


def order_id_of(response: dict[str, Any]) -> Optional[str]:
    order_id = response.get("order_id") or response.get("position_id")
    if order_id:
        return str(order_id)
    return None


def position_status_of(response: dict[str, Any]) -> str:
    """Position status from a command response or an order/events read.

    Command accepts use ``status: accepted`` plus ``position_status``.
    Order and event reads use ``status`` for the position itself.
    """
    position_status = response.get("position_status")
    if position_status:
        return str(position_status)
    status = response.get("status")
    if status and status != "accepted":
        return str(status)
    return "ordered"


class ManagedOrders:
    """``trades.json`` book of API responses, keyed by order id under each op."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._data: dict[str, dict[str, Any]] = _empty()
        self.load()

    def load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            backup = self.path.with_suffix(".json.bad")
            try:
                self.path.replace(backup)
            except OSError:
                logger.warning("Could not read managed orders %s: %s", self.path, exc)
                return
            logger.warning(
                "Could not read managed orders %s (%s); moved aside to %s",
                self.path,
                exc,
                backup,
            )
            return
        if not isinstance(raw, dict):
            backup = self.path.with_suffix(".json.bad")
            try:
                self.path.replace(backup)
            except OSError as exc:
                logger.warning("Managed orders file %s is not an object: %s", self.path, exc)
                return
            logger.warning(
                "Managed orders file %s is not an object; moved aside to %s",
                self.path,
                backup,
            )
            return
        loaded = _empty()
        for op in OPS:
            bucket = raw.get(op) or {}
            if isinstance(bucket, dict):
                loaded[op] = bucket
        self._data = loaded

    def record(self, op: str, response: dict[str, Any], order_id: Optional[str] = None) -> None:
        """Store ``response`` under ``op`` (``add``, ``update``, or ``delete``)."""
        if op not in OPS:
            raise ValueError(f"unknown managed op {op!r}")
        oid = order_id or order_id_of(response)
        if not oid:
            logger.warning("Managed %s skipped; API response has no order_id", op)
            return
        if op == "update" and oid in self._data["delete"]:
            return
        previous = self._data[op].get(oid) if isinstance(self._data[op].get(oid), dict) else {}
        sequence = _as_int(previous.get("sequence"))
        items = response.get("items") if isinstance(response.get("items"), list) else []
        for item in items:
            if isinstance(item, dict):
                sequence = max(sequence, _as_int(item.get("sequence")))
        self._data[op][oid] = {
            "order_id": oid,
            "recorded_at": _utc_now(),
            "sequence": sequence,
            "response": response,
        }
        try:
            self.save()
        except OSError as exc:
            logger.error("Could not write managed orders %s: %s", self.path, exc)
            return
        logger.info("Recorded managed %s order_id=%s file=%s", op, oid, self.path)

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self._data, indent=2, sort_keys=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(payload + "\n", encoding="utf-8")
        tmp.replace(self.path)

    def active(self) -> dict[str, dict[str, Any]]:
        """In-memory tracking state for orders that have not been deleted."""
        deleted = set(self._data["delete"])
        seen: list[str] = []
        for op in ("add", "update"):
            for oid in self._data[op]:
                if oid not in deleted and oid not in seen:
                    seen.append(oid)
        out: dict[str, dict[str, Any]] = {}
        for oid in seen:
            update = self._data["update"].get(oid) or {}
            added = self._data["add"].get(oid) or {}
            response = update.get("response") or added.get("response") or {}
            if not isinstance(response, dict):
                response = {}
            status = position_status_of(response)
            if status in TERMINAL_STATUSES:
                continue
            sequence = _as_int((update or added).get("sequence"))
            items = response.get("items") if isinstance(response.get("items"), list) else []
            for item in items:
                if isinstance(item, dict):
                    sequence = max(sequence, _as_int(item.get("sequence")))
            state: dict[str, Any] = {"status": status, "sequence": sequence}
            position_id = response.get("position_id")
            if position_id:
                state["position_id"] = position_id
            out[oid] = state
        return out

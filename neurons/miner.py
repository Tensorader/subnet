# The MIT License (MIT)
# Copyright © 2023 Yuma Rao
# Copyright © 2026 Tensorader

"""Tensorader miner — Bittensor 11.

Positions are submitted over signed HTTPS to the Tensorader API.
No Axon/Dendrite/Synapse stack (removed in bittensor v11).

API miner rows are created automatically from the subnet metagraph.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

# Allow `python neurons/miner.py` without PYTHONPATH / editable install.
_SUBNET_ROOT = Path(__file__).resolve().parent.parent
_NEURONS_ROOT = Path(__file__).resolve().parent
for _path in (_SUBNET_ROOT, _NEURONS_ROOT):
    _s = str(_path)
    if _s not in sys.path:
        sys.path.insert(0, _s)

from Tensorader.chain import ChainNeuron
from Tensorader.cli import parse_config, resolve_strategy_name
from Tensorader.client import TensoraderAPIClient, TensoraderAPIError
from Tensorader.const import MINER_LOOP_SECONDS
from Tensorader.logging_utils import log, setup_logging
from Tensorader.managed import TERMINAL_STATUSES, ManagedOrders
from Tensorader.strategy import load_strategy
from Tensorader.stream import MinerStream


_EXIT_EVENTS = frozenset(
    {
        "position.closed",
        "position.take_profit_triggered",
        "position.stop_loss_triggered",
        "position.liquidated",
    }
)
# Order status after a pushed event (others leave the status unchanged).
_STATUS_AFTER_EVENT = {
    "position.open_filled": "opened",
    "position.open_cancelled": "cancelled",
    "position.closed": "closed",
    "position.take_profit_triggered": "closed",
    "position.stop_loss_triggered": "closed",
    "position.liquidated": "liquidated",
}


def _events_body(items: list[dict]) -> dict:
    """Pushed events for one order, shaped like ``GET /v1/positions/{id}/events``."""
    items = sorted(items, key=lambda e: int(e.get("sequence") or 0))
    body: dict = {"items": items}
    for event in items:
        status = _STATUS_AFTER_EVENT.get(str(event.get("event_type") or ""))
        if status:
            body["status"] = status
            if status != "cancelled":
                body["position_id"] = event.get("position_id")
    return body


class Miner(ChainNeuron):
    """
    Tensorader miner.

    - Submits position intents to the Tensorader API over signed HTTPS.
    - Strategy is pluggable via --strategy <ClassName> or TENSORADER_STRATEGY.
    - Open, close, and cancel (unfilled orders only) are signed position commands.
    - Tracks each order by the order_id returned when the API accepts it.
    - Writes each API response to ../trades.json (subnet/trades.json) as add, update, or delete.
    - On-chain registration is enough; the API syncs miners from the metagraph.
    """

    def __init__(self, config=None):
        config = config or parse_config("miner")
        super().__init__(config)
        self.api_base = config.api_base
        # parse_config already applies CLI > TENSORADER_STRATEGY > IdleStrategy;
        # resolve again only if a hand-built config left strategy unset.
        strategy_name = getattr(config, "strategy", None) or resolve_strategy_name(None)
        try:
            self.strategy = load_strategy(strategy_name)
        except ValueError as exc:
            log.error("%s", exc)
            raise SystemExit(1) from exc

        hotkey = self.wallet.hotkey.ss58_address

        def sign_fn(message: str) -> str:
            sig = self.wallet.hotkey.sign(message.encode("utf-8"))
            return bytes(sig).hex()

        self.api = TensoraderAPIClient(self.api_base, hotkey, sign_fn)
        # Live order events + the API's own prices over one WebSocket.
        # TENSORADER_USE_WEBSOCKET=false keeps the REST polling loop.
        self.stream: MinerStream | None = None
        self._orphan_events: dict[str, list[dict]] = {}
        if os.environ.get("TENSORADER_USE_WEBSOCKET", "true").strip().lower() not in {"0", "false", "no", "off"}:
            self.stream = MinerStream(self.api).start()
            self.api.stream = self.stream
            if not self.stream.wait_connected(10.0):
                log.warning(
                    "Miner WebSocket not connected yet (%s); using REST until it is",
                    self.stream.last_error or "connecting",
                )
        # neurons/miner.py -> ../trades.json at the subnet repo root.
        self.managed = ManagedOrders((_NEURONS_ROOT / "../trades.json").resolve())
        if not self.managed.path.is_file():
            self.managed.save()
        self._tracked: dict[str, dict] = self.managed.active()
        self.open_position_count = len(self._tracked)
        log.info(
            "Miner ready uid=%s hotkey=%s api=%s strategy=%s managed=%s tracked=%s "
            "(API miner row comes from metagraph sync)",
            self.uid,
            hotkey,
            self.api_base,
            self.strategy.name,
            self.managed.path,
            len(self._tracked),
        )

    def _track_order(self, order_id: str, status: str) -> None:
        self._tracked[order_id] = {"status": status, "sequence": 0}
        # The API may have pushed this order's events before the submit reply.
        early = self._orphan_events.pop(order_id, None)
        if early:
            self._apply_events(order_id, self._tracked[order_id], _events_body(early))

    def close(self) -> None:
        if self.stream is not None:
            self.stream.close()
        super().close()

    def _list_live_orders(self) -> dict:
        stream = self.stream
        if stream is not None and stream.connected:
            try:
                return stream.orders(["ordered", "opened"])
            except Exception as exc:  # noqa: BLE001
                log.debug("stream orders failed, using REST: %s", exc)
        return self.api.list_orders(status=["ordered", "opened"])

    def _adopt_untracked_orders(self, pair: str) -> int:
        """Track live orders the API holds for ``pair`` that this miner lost.

        A submit whose reply never arrived (timeout) may still have been
        placed. The API then answers every new open with position_conflict,
        so pick the existing order up instead of retrying forever.
        """
        try:
            book = self._list_live_orders()
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not list orders to resync %s: %s", pair, exc)
            return 0
        adopted = 0
        for item in book.get("items") or []:
            order_id = item.get("order_id")
            if not order_id or order_id in self._tracked:
                continue
            if str(item.get("pair") or "").upper() != str(pair or "").upper():
                continue
            status = item.get("status") or "ordered"
            log.info("Resynced order the API already holds order_id=%s status=%s", order_id, status)
            self.managed.record("add", item, order_id=order_id)
            self._track_order(order_id, status)
            self.open_position_count += 1
            adopted += 1
        if adopted and hasattr(self.strategy, "_opened"):
            self.strategy._opened = True
        return adopted

    def poll_orders(self) -> None:
        """Track fills and exits for order_ids this miner received from the API.

        With the miner WebSocket connected, the API pushes events and nothing
        is polled. Otherwise each tracked order is polled over REST.
        """
        stream = self.stream
        if stream is not None and stream.connected:
            self._poll_orders_stream(stream)
        else:
            self._poll_orders_rest()

    def _poll_orders_rest(self) -> None:
        open_count = 0
        for order_id, state in list(self._tracked.items()):
            try:
                events = self.api.get_order_events(
                    order_id, after_sequence=int(state.get("sequence") or 0)
                )
            except Exception as exc:  # noqa: BLE001
                log.debug("order poll failed id=%s: %s", order_id, exc)
                if state.get("status") in {"ordered", "opened"}:
                    open_count += 1
                continue
            if self._apply_events(order_id, state, events):
                open_count += 1
        self.open_position_count = open_count

    def _poll_orders_stream(self, stream) -> None:  # noqa: ANN001
        if stream.take_resync():
            # (Re)connected: fetch anything missed while the socket was down.
            for order_id, state in list(self._tracked.items()):
                try:
                    events = stream.order_events(order_id, int(state.get("sequence") or 0))
                except Exception as exc:  # noqa: BLE001
                    log.debug("stream backfill failed id=%s: %s", order_id, exc)
                    continue
                self._apply_events(order_id, state, events)
        by_order: dict[str, list[dict]] = {}
        for event in stream.drain_events():
            order_id = str(event.get("position_id") or "")
            if order_id:
                by_order.setdefault(order_id, []).append(event)
        for order_id, items in by_order.items():
            state = self._tracked.get(order_id)
            if state is None:
                if len(self._orphan_events) >= 256:
                    self._orphan_events.pop(next(iter(self._orphan_events)))
                self._orphan_events.setdefault(order_id, []).extend(items)
                continue
            self._apply_events(order_id, state, _events_body(items))
        self.open_position_count = sum(
            1 for state in self._tracked.values() if state.get("status") in {"ordered", "opened"}
        )

    def _apply_events(self, order_id: str, state: dict, events: dict) -> bool:
        """Apply one order's new events. Returns True while the order is live."""
        seen = int(state.get("sequence") or 0)
        items = [e for e in events.get("items") or [] if int(e.get("sequence") or 0) > seen]
        new_status = events.get("status") or state.get("status")
        if events.get("position_id"):
            state["position_id"] = events["position_id"]
        for event in items:
            etype = event.get("event_type")
            seq = int(event.get("sequence") or 0)
            state["sequence"] = max(int(state.get("sequence") or 0), seq)
            payload = event.get("payload") or {}
            if etype == "position.open_filled":
                log.info(
                    "Order filled order_id=%s position_id=%s fill_price=%s quantity=%s fee=%s",
                    order_id,
                    state.get("position_id"),
                    payload.get("fill_price"),
                    payload.get("quantity"),
                    payload.get("open_fee"),
                )
            elif etype == "position.open_cancelled":
                log.info("Unfilled order cancelled order_id=%s", order_id)
            elif etype in _EXIT_EVENTS:
                log.info(
                    "Position exited order_id=%s event=%s reason=%s pnl=%s",
                    order_id,
                    etype,
                    payload.get("reason"),
                    payload.get("realized_pnl"),
                )

        changed = bool(items) or (bool(new_status) and new_status != state.get("status"))
        if new_status and new_status != state.get("status"):
            log.info(
                "Order status %s -> %s order_id=%s",
                state.get("status"),
                new_status,
                order_id,
            )
            state["status"] = new_status

        if new_status in TERMINAL_STATUSES:
            self.managed.record("delete", events, order_id=order_id)
            self._tracked.pop(order_id, None)
            return False
        if changed:
            self.managed.record("update", events, order_id=order_id)
        return True

    def run_strategy_tick(self) -> None:
        self.poll_orders()
        context = {
            "hotkey": self.wallet.hotkey.ss58_address,
            "uid": self.uid,
            "open_position_count": self.open_position_count,
            "netuid": self.netuid,
        }
        try:
            intents = list(self.strategy.next_intents(context))
        except Exception as exc:  # noqa: BLE001
            log.error("Strategy tick failed: %s", exc)
            return
        for intent in intents:
            try:
                resp = self.api.submit_position(intent.to_request())
                order_id = resp.get("order_id") or resp.get("position_id")
                position_status = resp.get("position_status") or "ordered"
                log.info(
                    "Submitted order command_id=%s order_id=%s status=%s",
                    resp.get("command_id"),
                    order_id,
                    position_status,
                )
                if intent.action == "open":
                    self.managed.record("add", resp, order_id=order_id)
                elif intent.action in {"close", "cancel"}:
                    self.managed.record(
                        "delete", resp, order_id=order_id or intent.order_id or intent.position_id
                    )
                if order_id and intent.action == "open":
                    self._track_order(order_id, position_status)
                    if position_status == "opened":
                        log.info("Order filled immediately order_id=%s", order_id)
                if intent.action == "open":
                    self.open_position_count += 1
                    if hasattr(self.strategy, "_opened"):
                        self.strategy._opened = True
                elif intent.action in {"close", "cancel"}:
                    if order_id:
                        self._tracked.pop(order_id, None)
                    if self.open_position_count > 0:
                        self.open_position_count -= 1
            except TensoraderAPIError as exc:
                if exc.retryable:
                    log.warning(
                        "%s %s not placed yet: %s Will try again next tick.",
                        intent.action,
                        intent.pair,
                        exc.message or exc.code,
                    )
                elif (
                    exc.code == "position_conflict"
                    and intent.action == "open"
                    and self._adopt_untracked_orders(intent.pair)
                ):
                    log.info("%s %s already has a live order; tracking it", intent.action, intent.pair)
                else:
                    log.error(
                        "%s %s rejected by API [%s]: %s (request_id=%s)",
                        intent.action,
                        intent.pair,
                        exc.code,
                        exc.message,
                        exc.request_id,
                    )
            except Exception as exc:  # noqa: BLE001
                log.error("Position submit failed: %s", exc)


if __name__ == "__main__":
    setup_logging()
    with Miner() as miner:
        interval = MINER_LOOP_SECONDS
        step = 0
        while True:
            miner.run_strategy_tick()
            if step % 12 == 0:
                log.info(
                    "Miner running strategy=%s api=%s tracked=%s open=%s",
                    miner.strategy.name,
                    miner.api_base,
                    len(miner._tracked),
                    miner.open_position_count,
                )
            if step % 60 == 0 and step > 0:
                try:
                    miner.resync_metagraph()
                except Exception as exc:  # noqa: BLE001
                    log.error("metagraph sync failed: %s", exc)
            time.sleep(interval)
            step += 1

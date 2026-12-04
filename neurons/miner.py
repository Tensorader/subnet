# The MIT License (MIT)
# Copyright © 2023 Yuma Rao
# Copyright © 2026 Tensorader

"""Tensorader miner — Bittensor 11.

Positions are submitted over signed HTTPS to the Tensorader API.
No Axon/Dendrite/Synapse stack (removed in bittensor v11).

API miner rows are created automatically from the subnet metagraph.
"""

from __future__ import annotations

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

    def _adopt_untracked_orders(self, pair: str) -> int:
        """Track live orders the API holds for ``pair`` that this miner lost.

        A submit whose reply never arrived (timeout) may still have been
        placed. The API then answers every new open with position_conflict,
        so pick the existing order up instead of retrying forever.
        """
        try:
            book = self.api.list_orders(status=["ordered", "opened"])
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
        """Track fills and exits for order_ids this miner received from the API."""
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

            new_status = events.get("status") or state.get("status")
            if events.get("position_id"):
                state["position_id"] = events["position_id"]
            for event in events.get("items") or []:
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
                elif etype in {
                    "position.closed",
                    "position.take_profit_triggered",
                    "position.stop_loss_triggered",
                    "position.liquidated",
                }:
                    log.info(
                        "Position exited order_id=%s event=%s reason=%s pnl=%s",
                        order_id,
                        etype,
                        payload.get("reason"),
                        payload.get("realized_pnl"),
                    )

            changed = bool(events.get("items")) or (
                bool(new_status) and new_status != state.get("status")
            )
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
            else:
                if changed:
                    self.managed.record("update", events, order_id=order_id)
                open_count += 1

        self.open_position_count = open_count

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

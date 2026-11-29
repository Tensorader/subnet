# The MIT License (MIT)
# Copyright © 2023 Yuma Rao
# Copyright © 2026 Tensorader

"""Tensorader miner — Bittensor 11.

Positions are submitted over signed HTTPS to the Tensorader API.
No Axon/Dendrite/Synapse stack (removed in bittensor v11).

API miner rows are created automatically from the subnet metagraph —
this process does not call /miners/register.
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
from Tensorader.client import TensoraderAPIClient
from Tensorader.const import MINER_LOOP_SECONDS
from Tensorader.logging_utils import log, setup_logging
from Tensorader.strategy import load_strategy


class Miner(ChainNeuron):
    """
    Tensorader miner.

    - Submits position intents to the Tensorader API over signed HTTPS.
    - Strategy is pluggable via --strategy <ClassName> or TENSORADER_STRATEGY.
    - Open, close, and cancel (unfilled orders only) are signed position commands.
    - Polls the API for fill / exit / cancel status of tracked positions.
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
        self.open_position_count = 0
        # position_id -> last observed status / event sequence
        self._tracked: dict[str, dict] = {}
        self._miner_id: str | None = None
        log.info(
            "Miner ready uid=%s hotkey=%s api=%s strategy=%s "
            "(API miner row comes from metagraph sync)",
            self.uid,
            hotkey,
            self.api_base,
            self.strategy.name,
        )

    def _resolve_miner_id(self) -> str | None:
        if self._miner_id:
            return self._miner_id
        try:
            summary = self.api.get_miner_by_hotkey()
            self._miner_id = summary.get("miner_id")
            return self._miner_id
        except Exception as exc:  # noqa: BLE001
            log.debug("miner lookup failed: %s", exc)
            return None

    def _track_position(self, position_id: str, status: str) -> None:
        self._tracked[position_id] = {"status": status, "sequence": 0}

    def _sync_open_count(self) -> None:
        miner_id = self._resolve_miner_id()
        if not miner_id:
            return
        try:
            payload = self.api.list_miner_positions(miner_id)
        except Exception as exc:  # noqa: BLE001
            log.debug("list positions failed: %s", exc)
            return
        items = payload.get("items") or []
        open_count = sum(1 for p in items if p.get("status") in {"ordered", "opened"})
        self.open_position_count = open_count
        for pos in items:
            pid = pos.get("position_id")
            if not pid:
                continue
            status = pos.get("status")
            if status in {"closed", "cancelled", "liquidated"}:
                self._tracked.pop(pid, None)
                continue
            if pid not in self._tracked:
                self._tracked[pid] = {
                    "status": status,
                    "sequence": int(pos.get("sequence") or 0),
                }

    def poll_fills(self) -> None:
        """Poll API for status transitions (fills, TP/SL, closes) on tracked positions."""
        for position_id, state in list(self._tracked.items()):
            try:
                events = self.api.get_position_events(
                    position_id, after_sequence=int(state.get("sequence") or 0)
                )
            except Exception as exc:  # noqa: BLE001
                log.debug("position events poll failed id=%s: %s", position_id, exc)
                continue

            new_status = events.get("status") or state.get("status")
            for event in events.get("items") or []:
                etype = event.get("event_type")
                seq = int(event.get("sequence") or 0)
                state["sequence"] = max(int(state.get("sequence") or 0), seq)
                payload = event.get("payload") or {}
                if etype == "position.open_filled":
                    log.info(
                        "Order filled position_id=%s fill_price=%s quantity=%s fee=%s",
                        position_id,
                        payload.get("fill_price"),
                        payload.get("quantity"),
                        payload.get("open_fee"),
                    )
                elif etype == "position.open_cancelled":
                    log.info("Unfilled order cancelled position_id=%s", position_id)
                elif etype in {
                    "position.closed",
                    "position.take_profit_triggered",
                    "position.stop_loss_triggered",
                    "position.liquidated",
                }:
                    log.info(
                        "Position exited position_id=%s event=%s reason=%s pnl=%s",
                        position_id,
                        etype,
                        payload.get("reason"),
                        payload.get("realized_pnl"),
                    )

            if new_status and new_status != state.get("status"):
                log.info(
                    "Position status %s -> %s position_id=%s",
                    state.get("status"),
                    new_status,
                    position_id,
                )
                state["status"] = new_status

            if new_status in {"closed", "cancelled", "liquidated"}:
                # Drop terminal positions so they are not polled forever.
                self._tracked.pop(position_id, None)

        self._sync_open_count()

    def run_strategy_tick(self) -> None:
        self.poll_fills()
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
                position_id = resp.get("position_id")
                position_status = resp.get("position_status") or "ordered"
                log.info(
                    "Submitted position command_id=%s position_id=%s status=%s",
                    resp.get("command_id"),
                    position_id,
                    position_status,
                )
                if position_id:
                    self._track_position(position_id, position_status)
                    if position_status == "opened":
                        log.info("Order filled immediately position_id=%s", position_id)
                if intent.action == "open":
                    self.open_position_count += 1
                    if hasattr(self.strategy, "_opened"):
                        self.strategy._opened = True
                elif intent.action in {"close", "cancel"} and self.open_position_count > 0:
                    self.open_position_count -= 1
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

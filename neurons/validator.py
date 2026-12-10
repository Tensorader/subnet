# The MIT License (MIT)
# Copyright © 2023 Yuma Rao
# Copyright © 2026 Tensorader

"""Tensorader validator — Bittensor 11.

Fetches miner performance from the simulation API, scores locally
(tas-score/1.8.0), and emits weights via bt.SetWeights.

While the API reports ``mining_stop`` (a superadmin reset, until start) the
validator sets weight 0.99 on UID 0 (burned) and splits 0.01 equally across
every other UID.

The API stores actions, status, and performance; validators own scoring.
The API later syncs resulting on-chain incentives back into Mongo.
"""

from __future__ import annotations

import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Allow `python neurons/validator.py` without PYTHONPATH / editable install.
_SUBNET_ROOT = Path(__file__).resolve().parent.parent
_NEURONS_ROOT = Path(__file__).resolve().parent
for _path in (_SUBNET_ROOT, _NEURONS_ROOT):
    _s = str(_path)
    if _s not in sys.path:
        sys.path.insert(0, _s)

from Tensorader.chain import ChainNeuron
from Tensorader.cli import parse_config
from Tensorader.client import TensoraderAPIClient
from Tensorader.const import (
    BURN_UID,
    MINING_STOP_BURN_WEIGHT,
    MINING_STOP_OTHERS_WEIGHT,
    SAFE_NO_WEIGHT_POLICY,
    VALIDATOR_LOOP_SECONDS,
)
from Tensorader.logging_utils import log, setup_logging
from Tensorader.scoring import (
    mining_stopped,
    plan_burn_weights,
    plan_weights_from_scores,
    score_miner_performance,
)
from Tensorader.scoring_consumer import scatter_scores
from Tensorader.stream import LeaderboardStream


class Validator(ChainNeuron):
    """Score miners from API performance fields and set on-chain weights."""

    def __init__(self, config=None):
        config = config or parse_config("validator")
        super().__init__(config)
        self.api_base = config.api_base

        hotkey = self.wallet.hotkey.ss58_address

        def sign_fn(message: str) -> str:
            sig = self.wallet.hotkey.sign(message.encode("utf-8"))
            return bytes(sig).hex()

        self.api = TensoraderAPIClient(self.api_base, hotkey, sign_fn)
        # Miner rows pushed over /v1/ws/miners (strategy_opens included; the
        # socket authenticates with this validator's hotkey).
        # TENSORADER_USE_WEBSOCKET=false keeps GET /v1/miners only.
        self.leaderboard: LeaderboardStream | None = None
        if os.environ.get("TENSORADER_USE_WEBSOCKET", "true").strip().lower() not in {"0", "false", "no", "off"}:
            self.leaderboard = LeaderboardStream(self.api).start()
        log.info(
            "Validator ready uid=%s hotkey=%s api=%s netuid=%s (local scoring)",
            self.uid,
            hotkey,
            self.api_base,
            self.netuid,
        )
        self.load_state()

    def close(self) -> None:
        if self.leaderboard is not None:
            self.leaderboard.close()
        super().close()

    def score_once(self) -> str:
        try:
            self.resync_metagraph()
        except Exception as exc:  # noqa: BLE001
            log.error("metagraph sync failed before scoring: %s", exc)
            return "metagraph_sync_failed"

        try:
            payload = None
            if self.leaderboard is not None:
                payload = self.leaderboard.snapshot(max_age=15.0)
            if payload is None:
                payload = self.api.list_miners()
        except Exception as exc:  # noqa: BLE001
            log.error(
                "Failed to fetch miner performance from %s/miners: %s",
                self.api_base.rstrip("/"),
                exc,
            )
            return "fetch_failed"

        if isinstance(payload, dict):
            items = payload.get("items") or payload.get("miners") or []
        else:
            items = payload or []

        health = None
        try:
            health = self.api.health()
        except Exception as exc:  # noqa: BLE001
            # Rows also carry mining_stop; health only covers an empty table.
            log.warning("health check failed; reading mining_stop from miner rows: %s", exc)
        if mining_stopped(items, health):
            return self._burn()

        scores = score_miner_performance(
            items, now=datetime.now(timezone.utc)
        )
        plan = plan_weights_from_scores(
            scores,
            list(self.metagraph.hotkeys),
            policy=SAFE_NO_WEIGHT_POLICY,
        )
        if plan.skip_set_weights:
            log.warning(
                "No eligible miners; skipping set_weights (safe no-weight policy). "
                "miners=%s metagraph_n=%s",
                len(items),
                self.metagraph.n,
            )
            self.save_state()
            return plan.reason

        self.scores = scatter_scores(int(self.metagraph.n), plan.uids, plan.weights)
        log.info(
            "Applying local scores to %s miners (uids=%s)",
            len(plan.uids),
            plan.uids,
        )
        outcome = self.set_weights_from_scores()
        if outcome in ("weights_set", "weights_rate_limited"):
            self.save_state()
        return outcome

    def _burn(self) -> str:
        """mining_stop: 0.99 on BURN_UID, 0.01 split across every other UID."""
        plan = plan_burn_weights(int(self.metagraph.n))
        if plan.skip_set_weights:
            log.warning("mining_stop: burn UID is not in the metagraph; skipping set_weights")
            return plan.reason
        self.scores = scatter_scores(int(self.metagraph.n), plan.uids, plan.weights)
        log.info(
            "mining_stop: weight %s on uid=%s, %s split across %s other uids",
            MINING_STOP_BURN_WEIGHT,
            BURN_UID,
            MINING_STOP_OTHERS_WEIGHT,
            len(plan.uids) - 1,
        )
        outcome = self.set_weights_from_scores()
        if outcome in ("weights_set", "weights_rate_limited"):
            self.save_state()
        return outcome


if __name__ == "__main__":
    setup_logging()
    with Validator() as validator:
        interval = VALIDATOR_LOOP_SECONDS
        while True:
            try:
                result = validator.score_once()
            except Exception:  # noqa: BLE001
                # Bad API data or a chain hiccup must not stop the validator:
                # log it and try again next tick (last on-chain weights stay).
                log.exception("Validator tick failed")
                result = "tick_failed"
            log.info("Validator tick result=%s", result)
            time.sleep(interval)

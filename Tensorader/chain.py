"""Bittensor 11 chain helpers: SyncClient, wallet, metagraph, set_weights."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import bittensor as bt
import numpy as np

from Tensorader import __spec_version__
from Tensorader.logging_utils import log

logger = logging.getLogger("tensorader.chain")


def blocks_until_weights_allowed(
    blocks_since_last_update: int | None, rate_limit: int
) -> int:
    """Blocks to wait before ``set_weights``. ``0`` means the chain window is open.

    Matches the SDK preflight: a missing LastUpdate or a non-positive rate limit
    allows the call, and the chain accepts once ``blocks_since_last_update``
    reaches ``rate_limit``.
    """
    if rate_limit <= 0 or blocks_since_last_update is None:
        return 0
    remaining = int(rate_limit) - int(blocks_since_last_update)
    return remaining if remaining > 0 else 0


class MetagraphView:
    """Thin adapter so callers can use ``.n`` / ``.hotkeys`` like the v10 metagraph."""

    def __init__(self, metagraph: bt.metagraph.Metagraph):
        self._mg = metagraph

    @property
    def raw(self) -> bt.metagraph.Metagraph:
        return self._mg

    @property
    def netuid(self) -> int:
        return int(self._mg.netuid)

    @property
    def block(self) -> int:
        return int(self._mg.block)

    @property
    def n(self) -> int:
        return int(self._mg.num_uids)

    @property
    def hotkeys(self) -> list[str]:
        return list(self._mg.hotkeys)

    @property
    def neurons(self):
        return self._mg.neurons

    def by_hotkey(self, hotkey: str):
        return self._mg.by_hotkey(hotkey)

    def __repr__(self) -> str:
        return repr(self._mg)


class ChainNeuron:
    """
    Shared BT11 wiring for miner and validator.

    - Wallet for identity / signing
    - SyncClient for reads + intents
    - Metagraph refresh + registration check
    - Optional set_weights via ``bt.SetWeights`` (auto commit-reveal)
    """

    def __init__(self, config: SimpleNamespace):
        self.config = config
        self.netuid = int(config.netuid)
        self.spec_version = int(__spec_version__)
        self.wallet = bt.Wallet(
            name=config.wallet_name,
            hotkey=config.wallet_hotkey,
            path=config.wallet_path,
        )
        self.client = bt.SyncClient(config.network).connect()
        self.metagraph = MetagraphView(self.client.subnets.metagraph(self.netuid))
        self.uid = self.client.neurons.uid(
            hotkey_ss58=self.wallet.hotkey.ss58_address,
            netuid=self.netuid,
        )
        if self.uid is None:
            raise SystemExit(
                f"Wallet {self.wallet.hotkey.ss58_address} is not registered on "
                f"netuid {self.netuid}. Register with btcli before running."
            )
        self.hotkeys = list(self.metagraph.hotkeys)
        self.scores = np.zeros(self.metagraph.n, dtype=np.float32)
        log.info(
            "neuron ready netuid=%s uid=%s hotkey=%s network=%s endpoint=%s n=%s",
            self.netuid,
            self.uid,
            self.wallet.hotkey.ss58_address,
            self.client.network,
            self.client.endpoint,
            self.metagraph.n,
        )

    def resync_metagraph(self) -> None:
        previous = list(self.hotkeys)
        self.metagraph = MetagraphView(self.client.subnets.metagraph(self.netuid))
        new_hotkeys = list(self.metagraph.hotkeys)
        if previous == new_hotkeys:
            return
        log.info("metagraph hotkeys changed; resizing score vector")
        new_scores = np.zeros(self.metagraph.n, dtype=np.float32)
        for uid, hotkey in enumerate(previous):
            if uid < len(new_hotkeys) and hotkey == new_hotkeys[uid] and uid < len(self.scores):
                new_scores[uid] = self.scores[uid]
        self.scores = new_scores
        self.hotkeys = new_hotkeys
        # UID can change if the hotkey moved; refresh.
        self.uid = self.client.neurons.uid(
            hotkey_ss58=self.wallet.hotkey.ss58_address,
            netuid=self.netuid,
        )

    def set_weights_from_scores(self) -> str:
        """Submit scores, or skip when the subnet weight window is still closed.

        Returns ``weights_set``, ``weights_rate_limited``, ``weights_disabled``,
        or ``weights_failed``. A rate limit is not a failure: the previous
        on-chain weights stay in place until the window opens.
        """
        if getattr(self.config, "disable_set_weights", False):
            log.info("set_weights disabled by config")
            return "weights_disabled"
        if self.scores.size == 0:
            log.warning("no scores to set")
            return "weights_failed"
        if np.isnan(self.scores).any():
            log.warning("scores contain NaN; replacing with zeros")
            self.scores = np.nan_to_num(self.scores, nan=0.0)

        norm = float(np.linalg.norm(self.scores, ord=1))
        if norm <= 0:
            log.warning("score L1 norm is zero; skipping set_weights")
            return "weights_failed"
        raw = (self.scores / norm).astype(float)
        uids = [i for i, w in enumerate(raw.tolist()) if w > 0]
        weights = [float(raw[i]) for i in uids]
        if not uids:
            log.warning("no positive weights after normalization")
            return "weights_failed"

        if self._weight_rate_limit_remaining() > 0:
            return "weights_rate_limited"

        intent = bt.SetWeights(
            netuid=self.netuid,
            uids=uids,
            weights=weights,
            version_key=self.spec_version,
        )
        try:
            result = self.client.execute(intent, self.wallet)
        except bt.ChainError as exc:
            if exc.code == bt.ErrorCode.RATE_LIMITED:
                log.warning("set_weights rate limited: %s", exc)
                return "weights_rate_limited"
            log.error("set_weights failed: %s", exc)
            return "weights_failed"
        if result.success:
            log.info("set_weights ok: %s", result.message)
            return "weights_set"
        log.error("set_weights failed: %s", result.message)
        return "weights_failed"

    def _weight_rate_limit_remaining(self) -> int:
        """Blocks until this hotkey may set weights again. ``0`` means try now.

        A failed read returns 0 so the extrinsic still runs and ``ChainError``
        can report the chain's own reason.
        """
        try:
            rate_limit = int(
                self.client.hyperparameters.weights_rate_limit(netuid=self.netuid) or 0
            )
            since = self.client.epochs.blocks_since_last_update(
                netuid=self.netuid, uid=int(self.uid)
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("weight rate-limit read failed; attempting set_weights: %s", exc)
            return 0
        if since is not None:
            since = int(since)
        remaining = blocks_until_weights_allowed(since, rate_limit)
        if remaining > 0:
            log.info(
                "skip set_weights: netuid %s weights last set %s blocks ago; "
                "rate limit is %s blocks. Retry in ~%s blocks.",
                self.netuid,
                since,
                rate_limit,
                remaining,
            )
        return remaining

    def _state_dir(self) -> Path:
        return Path(self.config.full_path)

    def save_state(self) -> None:
        base = self._state_dir()
        base.mkdir(parents=True, exist_ok=True)
        # Numeric arrays only — never allow_pickle on load.
        np.savez(
            base / "state.npz",
            step=int(getattr(self, "step", 0)),
            scores=np.asarray(self.scores, dtype=np.float32),
        )
        last_generated_at = getattr(self, "last_generated_at", None)
        meta = {
            "hotkeys": list(self.hotkeys),
            "last_snapshot_id": getattr(self, "last_snapshot_id", None),
            "last_generated_at": (
                last_generated_at.astimezone(timezone.utc).isoformat()
                if isinstance(last_generated_at, datetime)
                else None
            ),
        }
        (base / "state.meta.json").write_text(json.dumps(meta), encoding="utf-8")

    def load_state(self) -> None:
        base = self._state_dir()
        npz_path = base / "state.npz"
        meta_path = base / "state.meta.json"
        if npz_path.exists():
            try:
                state = np.load(npz_path, allow_pickle=False)
                self.scores = np.asarray(state["scores"], dtype=np.float32)
                self.step = int(state["step"]) if "step" in state.files else 0
            except ValueError:
                # Legacy object-array / pickle state — refuse to deserialize.
                log.warning(
                    "Refusing to load pickle-enabled state at %s; starting fresh scores",
                    npz_path,
                )
                self.scores = np.zeros(self.metagraph.n, dtype=np.float32)

        if meta_path.exists():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                log.warning("Failed to load state meta %s: %s", meta_path, exc)
                return
            hotkeys = meta.get("hotkeys")
            if isinstance(hotkeys, list) and hotkeys:
                self.hotkeys = [str(h) for h in hotkeys]
            self.last_snapshot_id = meta.get("last_snapshot_id")
            raw_ts = meta.get("last_generated_at")
            if raw_ts:
                try:
                    value = raw_ts[:-1] + "+00:00" if raw_ts.endswith("Z") else raw_ts
                    self.last_generated_at = datetime.fromisoformat(value).astimezone(
                        timezone.utc
                    )
                except ValueError:
                    self.last_generated_at = None
            log.info("loaded state from %s", base)
        elif npz_path.exists():
            log.info("loaded scores from %s (no meta)", npz_path)

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

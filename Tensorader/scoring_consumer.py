from __future__ import annotations

import hashlib
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

from Tensorader.const import (
    REQUEST_SKEW_SECONDS,
    SAFE_NO_WEIGHT_POLICY,
    SCORING_VERSION,
    SNAPSHOT_MAX_AGE_SECONDS,
)

logger = logging.getLogger(__name__)

# Opaque fixtures / legacy API markers — rejected unless allow_dev_signatures=True.
DEV_SIGNATURES = frozenset({"dev", "devsig", "metagraph_sync", "live", ""})
_CANONICAL_EXCLUDE = frozenset({"signature", "payload_sha256"})


def parse_dt(value: str) -> datetime:
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def canonical_payload_bytes(snapshot: dict[str, Any]) -> bytes:
    """Canonical JSON for hashing: exclude signature and the hash field itself."""
    body = {k: v for k, v in snapshot.items() if k not in _CANONICAL_EXCLUDE}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def payload_sha256(snapshot: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_payload_bytes(snapshot)).hexdigest()


@dataclass
class WeightPlan:
    uids: list[int]
    weights: list[float]
    skip_set_weights: bool
    reason: str
    snapshot_id: str
    generated_at: str


@dataclass
class SnapshotValidation:
    ok: bool
    reason: str
    snapshot: dict[str, Any]


def validate_snapshot(
    snapshot: dict[str, Any],
    *,
    now: Optional[datetime] = None,
    expected_scoring_version: str = SCORING_VERSION,
    expected_netuid: Optional[int] = None,
    publisher_hotkey: Optional[str] = None,
    verify_fn=None,
    last_generated_at: Optional[datetime] = None,
    last_snapshot_id: Optional[str] = None,
    allow_dev_signatures: bool = False,
    max_age_seconds: int = SNAPSHOT_MAX_AGE_SECONDS,
    max_future_skew_seconds: int = REQUEST_SKEW_SECONDS,
) -> SnapshotValidation:
    now = now or datetime.now(timezone.utc)
    required = {
        "snapshot_id",
        "generated_at",
        "valid_until",
        "entries",
        "payload_sha256",
        "scoring_version",
        "signature",
    }
    missing = required - set(snapshot)
    if missing:
        return SnapshotValidation(False, f"missing_fields:{sorted(missing)}", snapshot)

    if snapshot.get("scoring_version") != expected_scoring_version:
        return SnapshotValidation(False, "scoring_version_mismatch", snapshot)

    if expected_netuid is not None:
        if "netuid" not in snapshot:
            return SnapshotValidation(False, "missing_netuid", snapshot)
        try:
            if int(snapshot["netuid"]) != int(expected_netuid):
                return SnapshotValidation(False, "netuid_mismatch", snapshot)
        except (TypeError, ValueError):
            return SnapshotValidation(False, "netuid_mismatch", snapshot)

    try:
        generated_at = parse_dt(snapshot["generated_at"])
        valid_until = parse_dt(snapshot["valid_until"])
    except Exception:  # noqa: BLE001
        return SnapshotValidation(False, "invalid_timestamps", snapshot)

    if generated_at >= valid_until:
        return SnapshotValidation(False, "invalid_window", snapshot)

    future_skew = (generated_at - now).total_seconds()
    if future_skew > max_future_skew_seconds:
        return SnapshotValidation(False, "future_generated_at", snapshot)

    if now > valid_until:
        return SnapshotValidation(False, "expired", snapshot)

    age_seconds = (now - generated_at).total_seconds()
    if age_seconds > max_age_seconds:
        return SnapshotValidation(False, "too_old", snapshot)

    if last_generated_at and generated_at <= last_generated_at:
        return SnapshotValidation(False, "regressed", snapshot)

    snapshot_id = str(snapshot.get("snapshot_id") or "")
    if last_snapshot_id and snapshot_id and snapshot_id == str(last_snapshot_id):
        return SnapshotValidation(False, "duplicate_snapshot", snapshot)

    digest = payload_sha256(snapshot)
    if digest != snapshot.get("payload_sha256"):
        return SnapshotValidation(False, "payload_hash_mismatch", snapshot)

    signature = str(snapshot.get("signature") or "")
    is_dev = signature in DEV_SIGNATURES

    if allow_dev_signatures and is_dev:
        return SnapshotValidation(True, "ok", snapshot)

    if not publisher_hotkey:
        return SnapshotValidation(False, "missing_publisher_hotkey", snapshot)
    if verify_fn is None:
        return SnapshotValidation(False, "missing_verify_fn", snapshot)
    if is_dev:
        return SnapshotValidation(False, "dev_signature_rejected", snapshot)

    message = snapshot["payload_sha256"]
    if not verify_fn(publisher_hotkey, message, signature):
        return SnapshotValidation(False, "invalid_publisher_signature", snapshot)

    return SnapshotValidation(True, "ok", snapshot)


def _resolve_uid(entry: dict[str, Any], hotkeys: list[str]) -> Optional[int]:
    """Prefer on-chain miner_uid when it still matches the metagraph hotkey."""
    index = {hk: i for i, hk in enumerate(hotkeys)}
    hotkey = entry.get("hotkey")
    miner_uid = entry.get("miner_uid")

    if miner_uid is not None:
        try:
            uid = int(miner_uid)
        except (TypeError, ValueError):
            uid = None
        else:
            if 0 <= uid < len(hotkeys) and (hotkey is None or hotkeys[uid] == hotkey):
                return uid

    if hotkey in index:
        return index[hotkey]
    return None


def bind_entries_to_uids(
    entries: list[dict[str, Any]],
    hotkeys: list[str],
) -> list[tuple[int, float, dict[str, Any]]]:
    """Return (uid, weight_hint, entry) for neurons present in the metagraph."""
    bound: list[tuple[int, float, dict[str, Any]]] = []
    seen_uids: set[int] = set()
    for entry in entries:
        if not entry.get("eligible", False):
            continue
        uid = _resolve_uid(entry, hotkeys)
        if uid is None:
            continue
        if uid in seen_uids:
            logger.warning("Duplicate snapshot entry for uid=%s; keeping first", uid)
            continue
        try:
            weight = float(entry.get("weight_hint") or entry.get("raw_score") or 0.0)
        except (TypeError, ValueError):
            weight = 0.0
        if not math.isfinite(weight) or weight <= 0:
            continue
        seen_uids.add(uid)
        bound.append((uid, weight, entry))
    return bound


def plan_weights_from_snapshot(
    snapshot: dict[str, Any],
    hotkeys: list[str],
    *,
    n: Optional[int] = None,
    policy: str = SAFE_NO_WEIGHT_POLICY,
) -> WeightPlan:
    n = n if n is not None else len(hotkeys)
    bound = bind_entries_to_uids(snapshot.get("entries") or [], hotkeys)
    if not bound:
        return WeightPlan(
            uids=[],
            weights=[],
            skip_set_weights=(policy == "skip"),
            reason="no_eligible_miners",
            snapshot_id=str(snapshot.get("snapshot_id")),
            generated_at=str(snapshot.get("generated_at")),
        )

    total = sum(w for _, w, _ in bound)
    uids = [uid for uid, _, _ in bound]
    weights = [w / total for _, w, _ in bound]
    _ = n
    return WeightPlan(
        uids=uids,
        weights=weights,
        skip_set_weights=False,
        reason="ok",
        snapshot_id=str(snapshot.get("snapshot_id")),
        generated_at=str(snapshot.get("generated_at")),
    )


def scatter_scores(n: int, uids: list[int], weights: list[float]):
    import numpy as np

    scores = np.zeros(n, dtype=np.float32)
    for uid, weight in zip(uids, weights):
        if 0 <= uid < n and math.isfinite(weight):
            scores[uid] = weight
    return scores

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from Tensorader.scoring_consumer import (
    payload_sha256,
    plan_weights_from_snapshot,
    scatter_scores,
    validate_snapshot,
)


def _snapshot(
    entries,
    *,
    generated_at=None,
    valid_until=None,
    signature="dev",
    netuid=7,
    snapshot_id="snap-1",
):
    now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    generated_at = generated_at or now
    valid_until = valid_until or (now + timedelta(minutes=5))
    snap = {
        "snapshot_id": snapshot_id,
        "netuid": netuid,
        "generated_at": generated_at.isoformat().replace("+00:00", "Z"),
        "valid_until": valid_until.isoformat().replace("+00:00", "Z"),
        "scoring_version": "tas-score/1.0.0",
        "entries": entries,
        "signature": signature,
    }
    snap["payload_sha256"] = payload_sha256(snap)
    return snap


def test_reject_expired_snapshot():
    now = datetime(2026, 11, 24, 12, 10, tzinfo=timezone.utc)
    snap = _snapshot(
        [],
        generated_at=now - timedelta(minutes=10),
        valid_until=now - timedelta(minutes=1),
    )
    result = validate_snapshot(snap, now=now, allow_dev_signatures=True)
    assert result.ok is False
    assert result.reason == "expired"


def test_reject_too_old_snapshot():
    now = datetime(2026, 11, 24, 12, 10, tzinfo=timezone.utc)
    snap = _snapshot(
        [],
        generated_at=now - timedelta(minutes=10),
        valid_until=now + timedelta(minutes=5),
    )
    result = validate_snapshot(
        snap, now=now, allow_dev_signatures=True, max_age_seconds=300
    )
    assert result.ok is False
    assert result.reason == "too_old"


def test_reject_regressed_snapshot():
    now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    snap = _snapshot([], generated_at=now - timedelta(minutes=2))
    result = validate_snapshot(
        snap, now=now, last_generated_at=now, allow_dev_signatures=True
    )
    assert result.ok is False
    assert result.reason == "regressed"


def test_reject_duplicate_snapshot_id():
    now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    snap = _snapshot([], snapshot_id="snap-dup")
    result = validate_snapshot(
        snap,
        now=now,
        last_snapshot_id="snap-dup",
        allow_dev_signatures=True,
    )
    assert result.ok is False
    assert result.reason == "duplicate_snapshot"


def test_reject_payload_hash_mismatch():
    now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    snap = _snapshot([])
    snap["payload_sha256"] = "0" * 64
    result = validate_snapshot(snap, now=now, allow_dev_signatures=True)
    assert result.ok is False
    assert result.reason == "payload_hash_mismatch"


def test_reject_dev_signature_without_allow():
    now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    snap = _snapshot([])
    result = validate_snapshot(
        snap,
        now=now,
        expected_netuid=7,
        publisher_hotkey="5Publisher",
        verify_fn=lambda *_: True,
        allow_dev_signatures=False,
    )
    assert result.ok is False
    assert result.reason == "dev_signature_rejected"


def test_require_publisher_when_not_dev():
    now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    snap = _snapshot([], signature="ab" * 32)
    # Fix hash after signature change
    snap["payload_sha256"] = payload_sha256(snap)
    result = validate_snapshot(snap, now=now, allow_dev_signatures=False)
    assert result.ok is False
    assert result.reason == "missing_publisher_hotkey"


def test_verify_fn_is_invoked():
    now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    snap = _snapshot([], signature="ab" * 32)
    snap["payload_sha256"] = payload_sha256(snap)
    calls: list[tuple] = []

    def verify_fn(hotkey, message, signature):
        calls.append((hotkey, message, signature))
        return True

    result = validate_snapshot(
        snap,
        now=now,
        expected_netuid=7,
        publisher_hotkey="5Publisher",
        verify_fn=verify_fn,
    )
    assert result.ok is True
    assert calls == [("5Publisher", snap["payload_sha256"], "ab" * 32)]


def test_hotkey_binding_and_skip_policy():
    snap = _snapshot(
        [
            {
                "hotkey": "hk_a",
                "eligible": True,
                "weight_hint": "0.75",
                "raw_score": "1.0",
            },
            {
                "hotkey": "hk_missing",
                "eligible": True,
                "weight_hint": "0.25",
                "raw_score": "0.5",
            },
            {
                "hotkey": "hk_b",
                "eligible": False,
                "weight_hint": "0.9",
                "raw_score": "2.0",
            },
        ]
    )
    hotkeys = ["hk_a", "hk_b", "hk_c"]
    plan = plan_weights_from_snapshot(snap, hotkeys, n=3)
    assert plan.skip_set_weights is False
    assert plan.uids == [0]
    assert abs(plan.weights[0] - 1.0) < 1e-9

    empty = plan_weights_from_snapshot(_snapshot([]), hotkeys, n=3)
    assert empty.skip_set_weights is True
    assert empty.reason == "no_eligible_miners"


def test_miner_uid_binding_preferred():
    snap = _snapshot(
        [
            {
                "hotkey": "hk_c",
                "miner_uid": 2,
                "eligible": True,
                "weight_hint": "1.0",
                "raw_score": "1.0",
            }
        ]
    )
    plan = plan_weights_from_snapshot(snap, ["hk_a", "hk_b", "hk_c"], n=3)
    assert plan.uids == [2]


def test_duplicate_uid_and_nan_weights_ignored():
    snap = _snapshot(
        [
            {
                "hotkey": "hk_a",
                "eligible": True,
                "weight_hint": "1.0",
                "raw_score": "1.0",
            },
            {
                "hotkey": "hk_a",
                "eligible": True,
                "weight_hint": "9.0",
                "raw_score": "9.0",
            },
            {
                "hotkey": "hk_b",
                "eligible": True,
                "weight_hint": "nan",
                "raw_score": "nan",
            },
        ]
    )
    plan = plan_weights_from_snapshot(snap, ["hk_a", "hk_b"], n=2)
    assert plan.uids == [0]
    assert abs(plan.weights[0] - 1.0) < 1e-9


def test_netuid_mismatch_rejected():
    now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    snap = _snapshot([], netuid=7)
    result = validate_snapshot(
        snap, now=now, expected_netuid=651, allow_dev_signatures=True
    )
    assert result.ok is False
    assert result.reason == "netuid_mismatch"


def test_missing_netuid_rejected():
    now = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    snap = _snapshot([])
    del snap["netuid"]
    snap["payload_sha256"] = payload_sha256(snap)
    result = validate_snapshot(
        snap, now=now, expected_netuid=7, allow_dev_signatures=True
    )
    assert result.ok is False
    assert result.reason == "missing_netuid"


def test_scatter_and_malformed_weights():
    scores = scatter_scores(4, [1, 3], [0.25, 0.75])
    assert float(scores[1]) == 0.25
    assert float(scores[3]) == 0.75
    assert float(scores[0]) == 0.0

    snap = _snapshot(
        [{"hotkey": "hk_a", "eligible": True, "weight_hint": "nope", "raw_score": "bad"}]
    )
    plan = plan_weights_from_snapshot(snap, ["hk_a"], n=1)
    assert plan.skip_set_weights is True

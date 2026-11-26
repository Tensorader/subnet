from __future__ import annotations

import pytest

from Tensorader.cli import validate_api_base
from Tensorader.crypto import verify_sr25519
from Tensorader.scoring_consumer import payload_sha256, validate_snapshot


def test_validate_api_base_https_and_loopback():
    assert validate_api_base("https://tensorader.com/api/v1").startswith("https://")
    assert validate_api_base("http://localhost:8000/api/v1").startswith("http://")
    assert validate_api_base("http://127.0.0.1:8000/api/v1").startswith("http://")


def test_validate_api_base_rejects_plain_http(monkeypatch):
    monkeypatch.delenv("TENSORADER_ALLOW_INSECURE_HTTP", raising=False)
    with pytest.raises(SystemExit):
        validate_api_base("http://example.com/api/v1")


def test_validate_api_base_allow_insecure(monkeypatch):
    monkeypatch.setenv("TENSORADER_ALLOW_INSECURE_HTTP", "1")
    assert validate_api_base("http://example.com/api/v1").startswith("http://")


def test_sr25519_roundtrip_and_snapshot_verify():
    from bittensor_wallet import Keypair

    kp = Keypair.create_from_uri("//Alice")
    snap = {
        "snapshot_id": "snap-crypto",
        "netuid": 7,
        "generated_at": "2026-11-24T12:00:00+00:00",
        "valid_until": "2026-11-24T12:05:00+00:00",
        "scoring_version": "tas-score/1.0.0",
        "entries": [],
        "signature": "",
    }
    digest = payload_sha256(snap)
    snap["payload_sha256"] = digest
    snap["signature"] = bytes(kp.sign(digest)).hex()

    assert verify_sr25519(kp.ss58_address, digest, snap["signature"])
    result = validate_snapshot(
        snap,
        now=__import__("datetime").datetime(2026, 11, 24, 12, 1, tzinfo=__import__("datetime").timezone.utc),
        expected_netuid=7,
        publisher_hotkey=kp.ss58_address,
        verify_fn=verify_sr25519,
    )
    assert result.ok is True

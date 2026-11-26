from __future__ import annotations

from decimal import Decimal

from Tensorader.client import TensoraderAPIClient, build_signed_message
from Tensorader.strategy import (
    DemoLimitStrategy,
    IdleStrategy,
    list_strategy_classes,
    load_strategy,
)


def test_signed_message_stable():
    msg = build_signed_message(
        contract_version="0.1.0",
        method="POST",
        path="/v1/positions",
        timestamp="2026-11-24T12:00:00.000000Z",
        nonce="n1",
        idempotency_key="i1",
        body=b"{}",
    )
    assert msg.startswith("TENSORADER\n0.1.0\nPOST\n/v1/positions\n")
    assert msg.count("\n") == 7


def test_client_builds_auth_headers(monkeypatch):
    signed = {}

    def sign_fn(message: str) -> str:
        signed["message"] = message
        return "ab" * 32

    client = TensoraderAPIClient("https://tensoralgosignals.com/api/v1", "5Hotkey", sign_fn)
    headers = client._headers("POST", "/positions", b"{}", "idem-1")
    assert headers["X-Tensorader-Hotkey"] == "5Hotkey"
    assert headers["X-Tensorader-Signature"] == "ab" * 32
    assert headers["Idempotency-Key"] == "idem-1"
    assert "TENSORADER" in signed["message"]
    assert "/v1/positions" in signed["message"]
    assert "/api/v1/positions" not in signed["message"]


def test_strategies(monkeypatch):
    idle = load_strategy("IdleStrategy")
    assert idle.next_intents({"open_position_count": 0}) == []

    monkeypatch.setattr(
        "Tensorader.strategy.demo_limit.fetch_binance_price",
        lambda symbol="BTCUSDT", timeout=10.0: "90000.00000000",
    )
    demo = load_strategy("DemoLimitStrategy")
    assert isinstance(demo, DemoLimitStrategy)
    intents = demo.next_intents({"hotkey": "5ABCDEFGH", "open_position_count": 0})
    assert len(intents) == 1
    body = intents[0].to_request()
    assert body["action"] == "open"
    assert body["pair"] == "BTCUSDT"
    assert body["side"] == "long"
    assert body["leverage"] == 2
    assert body["limit_price"] == "90000.00000000"
    assert Decimal(body["take_profit"]) == Decimal("94500.00000000")
    assert Decimal(body["stop_loss"]) == Decimal("88200.00000000")
    assert demo.next_intents({"open_position_count": 0}) == []
    assert isinstance(IdleStrategy(), IdleStrategy)

    classes = list_strategy_classes()
    assert "IdleStrategy" in classes
    assert "DemoLimitStrategy" in classes


def test_load_strategy_unknown():
    try:
        load_strategy("NotARealStrategy")
        assert False, "expected ValueError"
    except ValueError as exc:
        assert "Unknown strategy" in str(exc)
        assert "IdleStrategy" in str(exc)


def test_resolve_strategy_name_precedence(monkeypatch):
    from Tensorader.cli import parse_config, resolve_strategy_name

    monkeypatch.delenv("TENSORADER_STRATEGY", raising=False)
    assert resolve_strategy_name(None) == "IdleStrategy"
    assert resolve_strategy_name("") == "IdleStrategy"
    assert resolve_strategy_name("DemoLimitStrategy") == "DemoLimitStrategy"

    monkeypatch.setenv("TENSORADER_STRATEGY", "DemoLimitStrategy")
    assert resolve_strategy_name(None) == "DemoLimitStrategy"
    assert resolve_strategy_name("IdleStrategy") == "IdleStrategy"

    argv = [
        "--netuid",
        "1",
        "--wallet.name",
        "w",
        "--wallet.hotkey",
        "h",
        "--strategy",
        "DemoLimitStrategy",
    ]
    cfg = parse_config("miner", argv=argv)
    assert cfg.strategy == "DemoLimitStrategy"

    cfg_default = parse_config(
        "miner",
        argv=["--netuid", "1", "--wallet.name", "w", "--wallet.hotkey", "h"],
    )
    assert cfg_default.strategy == "DemoLimitStrategy"

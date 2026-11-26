from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from Tensorader.scoring import plan_weights_from_scores, score_equity_histories
from Tensorader.scoring_consumer import scatter_scores


class MockSubtensor:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.fail = False

    def set_weights(self, *, wallet, netuid, uids, weights, version_key=0, **_):
        if self.fail:
            return False, "boom"
        self.calls.append(
            {"wallet": wallet, "netuid": netuid, "uids": list(uids), "weights": list(weights)}
        )
        return True, "ok"


class MockValidator:
    def __init__(self, hotkeys: list[str]):
        self.metagraph = SimpleNamespace(hotkeys=hotkeys, n=len(hotkeys))
        self.subtensor = MockSubtensor()
        self.wallet = SimpleNamespace(name="mock")
        self.config = SimpleNamespace(netuid=1, disable_set_weights=False)
        self.scores = None
        self.saved = False

    def set_weights_from_scores(self) -> bool:
        if getattr(self.config, "disable_set_weights", False):
            return False
        uids = [i for i, s in enumerate(self.scores) if float(s) > 0]
        weights = [float(self.scores[i]) for i in uids]
        ok, _ = self.subtensor.set_weights(
            wallet=self.wallet,
            netuid=self.config.netuid,
            uids=uids,
            weights=weights,
        )
        return bool(ok)

    def save_state(self) -> None:
        self.saved = True

    def apply_histories(self, items: list[dict]) -> str:
        scores = score_equity_histories(
            items, now=datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
        )
        plan = plan_weights_from_scores(scores, list(self.metagraph.hotkeys))
        if plan.skip_set_weights:
            self.save_state()
            return plan.reason
        self.scores = scatter_scores(int(self.metagraph.n), plan.uids, plan.weights)
        if not self.set_weights_from_scores():
            return "weights_failed"
        self.save_state()
        return "weights_set"


def _ohlc(close: str) -> dict:
    return {"open": close, "high": close, "low": close, "close": close, "sample_count": 1}


def _item(hotkey: str, uid: int, equities: list[str], *, hours_ago_cmd: float = 0.1):
    now = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    start = now - timedelta(minutes=max(len(equities) - 1, 0))
    return {
        "hotkey": hotkey,
        "miner_uid": uid,
        "coldkey": "ck",
        "start_time": start.isoformat().replace("+00:00", "Z"),
        "ema_1d": "10000",
        "equity_data": [_ohlc(x) for x in equities],
        "initial_funds": "10000",
        "registered_at": (now - timedelta(days=2)).isoformat().replace("+00:00", "Z"),
        "last_accepted_command_at": (now - timedelta(hours=hours_ago_cmd))
        .isoformat()
        .replace("+00:00", "Z"),
        "current_equity": equities[-1],
        "pnl_percent": str((float(equities[-1]) / 10000 - 1) * 100),
        "max_risk_percent": "1.0",
        "drawdown_percent": "0.5",
        "daily_pnl_percent": "0.5",
        "daily_risk_percent": "1.0",
        "running_seconds": 172800,
        "open_position_count": 0,
    }


def test_mock_chain_set_weights_from_equity():
    validator = MockValidator(["hk0", "hk1", "hk2"])
    result = validator.apply_histories(
        [
            _item("hk0", 0, ["10000", "10200", "10400"]),
            _item("hk2", 2, ["10000", "10050", "10100"]),
            _item("hk1", 1, ["10000", "10000"], hours_ago_cmd=24),
        ]
    )
    assert result == "weights_set"
    assert len(validator.subtensor.calls) == 1
    call = validator.subtensor.calls[0]
    assert call["uids"] == [0, 2] or 0 in call["uids"]
    assert abs(sum(call["weights"]) - 1.0) < 1e-6
    assert validator.saved is True


def test_mock_chain_skips_when_no_eligible():
    validator = MockValidator(["hk0"])
    result = validator.apply_histories(
        [_item("hk0", 0, ["10000", "11000"], hours_ago_cmd=24)]
    )
    assert result == "no_eligible_miners"
    assert validator.subtensor.calls == []

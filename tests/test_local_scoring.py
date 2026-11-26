from __future__ import annotations

from datetime import datetime, timedelta, timezone

from Tensorader.scoring import plan_weights_from_scores, score_equity_histories


def _ohlc(close: str, *, high: str | None = None, low: str | None = None) -> dict:
    return {
        "open": close,
        "high": high or close,
        "low": low or close,
        "close": close,
        "sample_count": 1,
    }


def test_score_equity_histories_and_plan_weights():
    now = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    start = now - timedelta(minutes=3)
    items = [
        {
            "hotkey": "hk0",
            "miner_uid": 0,
            "coldkey": "ck0",
            "start_time": start.isoformat().replace("+00:00", "Z"),
            "ema_1d": "10000",
            "equity_data": [
                _ohlc("10000"),
                _ohlc("10100", high="10150"),
                _ohlc("10200"),
                _ohlc("10300"),
            ],
            "initial_funds": "10000",
            "registered_at": (now - timedelta(days=2)).isoformat().replace("+00:00", "Z"),
            "last_accepted_command_at": (now - timedelta(minutes=5))
            .isoformat()
            .replace("+00:00", "Z"),
            "current_equity": "10300",
            "pnl_percent": "3.0",
            "max_risk_percent": "1.5",
            "drawdown_percent": "0.5",
            "daily_pnl_percent": "1.0",
            "daily_risk_percent": "1.0",
            "running_seconds": 172800,
            "open_position_count": 1,
        },
        {
            "hotkey": "hk1",
            "miner_uid": 1,
            "coldkey": "ck1",
            "start_time": start.isoformat().replace("+00:00", "Z"),
            "ema_1d": "10000",
            "equity_data": [_ohlc("10000"), _ohlc("10000"), _ohlc("10000"), _ohlc("10000")],
            "initial_funds": "10000",
            "registered_at": (now - timedelta(days=2)).isoformat().replace("+00:00", "Z"),
            "last_accepted_command_at": (now - timedelta(minutes=5))
            .isoformat()
            .replace("+00:00", "Z"),
            "current_equity": "10000",
            "pnl_percent": "0.0",
            "max_risk_percent": "0.0",
            "drawdown_percent": "0.0",
            "daily_pnl_percent": "0.0",
            "daily_risk_percent": "0.0",
            "running_seconds": 172800,
            "open_position_count": 0,
        },
    ]
    scores = score_equity_histories(items, now=now)
    assert scores[0].hotkey == "hk0"
    assert scores[0].raw_score > scores[1].raw_score
    assert scores[0].components["api_pnl_percent"] == 3.0
    assert scores[0].components["api_max_risk_percent"] == 1.5
    plan = plan_weights_from_scores(scores, ["hk0", "hk1", "hk2"])
    assert plan.skip_set_weights is False
    assert 0 in plan.uids
    assert abs(sum(plan.weights) - 1.0) < 1e-9


def test_inactive_miner_eliminated():
    now = datetime(2026, 11, 26, 12, 0, tzinfo=timezone.utc)
    items = [
        {
            "hotkey": "hk0",
            "miner_uid": 0,
            "equity_data": [_ohlc("10000"), _ohlc("11000")],
            "start_time": (now - timedelta(minutes=1)).isoformat().replace("+00:00", "Z"),
            "initial_funds": "10000",
            "registered_at": (now - timedelta(days=5)).isoformat().replace("+00:00", "Z"),
            "last_accepted_command_at": (now - timedelta(hours=24))
            .isoformat()
            .replace("+00:00", "Z"),
            "current_equity": "11000",
            "pnl_percent": "10.0",
            "max_risk_percent": "2.0",
            "drawdown_percent": "0.0",
            "daily_risk_percent": "1.0",
        }
    ]
    scores = score_equity_histories(items, now=now)
    assert scores[0].eligible is False
    assert scores[0].reason == "inactivity"
    plan = plan_weights_from_scores(scores, ["hk0"])
    assert plan.skip_set_weights is True

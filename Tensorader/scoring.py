"""Validator-local scoring (tas-score/1.0.0) over API equity histories."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from Tensorader.const import SAFE_NO_WEIGHT_POLICY, SCORING_VERSION

EPSILON = 1e-9
MAR_MAX = 3.0
MAR_K = 2.0
CONS_MAX = 1.0
CONS_K = 0.5
CONS_PENALTY = 2.0
TREND_MAX = 0.5
TREND_SCALE = 0.05
RISK_ALPHA = 4.0
RISK_POWER = 2.0
EMA_INFLUENCE = 0.05
EMA_REFERENCE_RETURN = 1.0


@dataclass
class MinerScore:
    hotkey: str
    miner_uid: Optional[int]
    raw_score: float
    weight: float
    eligible: bool
    reason: Optional[str]
    components: dict[str, Any]


@dataclass
class WeightPlan:
    uids: list[int]
    weights: list[float]
    skip_set_weights: bool
    reason: str


def _f(value: Decimal | float | str) -> float:
    return float(value)


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def compute_components(
    balances: list[float],
    daily_returns: list[float],
    *,
    current_equity: float,
    account_return: float,
    latest_daily_risk: float,
    last_accepted: Optional[datetime],
    registered_at: datetime,
    generated_at: datetime,
    initial_balance: float,
) -> dict[str, Any]:
    if len(balances) < 1:
        balances = [initial_balance, current_equity]
    b0 = balances[0]
    bn = balances[-1]
    pnl_30 = (bn - b0) / b0 if b0 else 0.0

    peak = balances[0]
    dd_30 = 0.0
    for b in balances:
        if b > peak:
            peak = b
        if peak > 0:
            dd = (peak - b) / peak
            if dd > dd_30:
                dd_30 = dd

    if daily_returns:
        wins = sum(1 for r in daily_returns if r > 0)
        win_rate_30 = wins / len(daily_returns)
        gross_gain = sum(max(r, 0.0) for r in daily_returns)
        gross_loss = sum(abs(min(r, 0.0)) for r in daily_returns)
    else:
        win_rate_30 = 0.0
        gross_gain = 0.0
        gross_loss = 0.0

    if gross_loss > 0:
        pf_30 = gross_gain / gross_loss
    elif gross_gain > 0:
        pf_30 = 10.0
    else:
        pf_30 = 0.0

    c = balances[0]
    for b in balances[1:]:
        c = 0.3 * b + 0.7 * c
    consistency_30 = (c - balances[0]) / balances[0] if balances[0] else 0.0

    n = len(balances)
    if n < 2 or b0 == 0:
        trend_30 = 0.0
    else:
        xs = list(range(n))
        x_bar = sum(xs) / n
        b_bar = sum(balances) / n
        num = sum((x - x_bar) * (b - b_bar) for x, b in zip(xs, balances))
        den = sum((x - x_bar) ** 2 for x in xs)
        slope = num / max(den, EPSILON)
        trend_30 = slope / b0

    mar = max(pnl_30, 0.0) / max(dd_30, EPSILON)
    phi_mar = MAR_MAX * mar / (mar + MAR_K)

    pf_safe = max(pf_30, EPSILON)
    pf_gate = 1.0 / (1.0 + math.exp(-math.log(pf_safe)))
    phi_wr = win_rate_30 * pf_gate

    if consistency_30 >= 0:
        phi_consistency = CONS_MAX * consistency_30 / (consistency_30 + CONS_K)
    else:
        phi_consistency = -CONS_PENALTY * (consistency_30**2)

    phi_trend = TREND_MAX * math.tanh(trend_30 / TREND_SCALE)
    rho_30 = math.exp(-RISK_ALPHA * (max(dd_30, 0.0) ** RISK_POWER))
    score_30 = rho_30 * (phi_mar + phi_wr + phi_consistency + phi_trend)

    alpha_lt = 2.0 / (90 + 1)
    ema = initial_balance
    for close in balances:
        ema = alpha_lt * close + (1.0 - alpha_lt) * ema
    ema_return = (ema - initial_balance) / initial_balance if initial_balance else 0.0
    if 1.0 + ema_return <= 0.000001:
        ema_multiplier = 0.95
    else:
        log_ratio = math.log(1.0 + ema_return) / math.log(1.0 + EMA_REFERENCE_RETURN)
        log_ratio = max(-1.0, min(1.0, log_ratio))
        ema_multiplier = 1.0 + EMA_INFLUENCE * log_ratio

    last_cmd = last_accepted or registered_at
    inactive = (generated_at - last_cmd) > timedelta(hours=12)
    eliminated = False
    reason = None
    if current_equity <= 0 or account_return <= -1:
        eliminated = True
        reason = "ruin"
    elif latest_daily_risk > 0.25:
        eliminated = True
        reason = "daily_risk"
    elif inactive:
        eliminated = True
        reason = "inactivity"

    raw_score = 0.0 if eliminated else max(ema_multiplier * score_30, 0.0)
    return {
        "pnl_30": pnl_30,
        "max_drawdown_30": dd_30,
        "win_rate_30": win_rate_30,
        "profit_factor_30": pf_30,
        "consistency_30": consistency_30,
        "trend_30": trend_30,
        "phi_mar": phi_mar,
        "phi_wr": phi_wr,
        "phi_consistency": phi_consistency,
        "phi_trend": phi_trend,
        "risk_decay_30": rho_30,
        "score_30": score_30,
        "ema_long_term": ema,
        "ema_multiplier": ema_multiplier,
        "eliminated": eliminated,
        "reason": reason,
        "raw_score": raw_score,
        "scoring_version": SCORING_VERSION,
    }


def allocate_weights(raw_scores: list[tuple[str, float]]) -> dict[str, float]:
    eligible = [(h, s) for h, s in raw_scores if s > 0]
    eligible.sort(key=lambda x: (-x[1], x[0]))
    n = len(eligible)
    if n == 0:
        return {}
    if n == 1:
        return {eligible[0][0]: 1.0}

    top_count = max(1, math.ceil(0.20 * n))
    top = eligible[:top_count]
    rest = eligible[top_count:]
    weights: dict[str, float] = {}
    top_sum = sum(s for _, s in top)
    rest_sum = sum(s for _, s in rest)
    for h, s in top:
        weights[h] = 0.80 * s / top_sum if top_sum else 0.0
    if rest:
        for h, s in rest:
            weights[h] = 0.20 * s / rest_sum if rest_sum else 0.0
    else:
        total = sum(weights.values())
        if total:
            weights = {h: w / total for h, w in weights.items()}
    return weights


def _bar_close(raw: Any) -> float:
    if isinstance(raw, dict):
        value = raw.get("close")
        if value is None:
            value = raw.get("c")
        return _f(value or 0)
    return _f(raw)


def _bar_high(raw: Any) -> float:
    if isinstance(raw, dict):
        value = raw.get("high")
        if value is None:
            value = raw.get("h")
        if value is None:
            return _bar_close(raw)
        return _f(value)
    return _f(raw)


def _bar_low(raw: Any) -> float:
    if isinstance(raw, dict):
        value = raw.get("low")
        if value is None:
            value = raw.get("l")
        if value is None:
            return _bar_close(raw)
        return _f(value)
    return _f(raw)


def _closes_from_equity_data(equity_data: list[Any]) -> list[float]:
    return [_bar_close(x) for x in equity_data]


def _max_drawdown_from_ohlc(equity_data: list[Any]) -> float:
    """Peak-to-trough drawdown using bar highs as peaks and lows as troughs."""
    peak = 0.0
    dd = 0.0
    for raw in equity_data:
        high = _bar_high(raw)
        low = _bar_low(raw)
        peak = max(peak, high)
        if peak > 0:
            dd = max(dd, (peak - low) / peak)
    return dd


def _daily_returns_from_equity(
    closes: list[float], start_time: Optional[datetime]
) -> list[float]:
    """Collapse 1m equity closes into UTC-day closes and return day-over-day returns."""
    if not closes or start_time is None:
        return []
    by_day: dict[datetime, float] = {}
    for i, equity in enumerate(closes):
        ts = start_time + timedelta(minutes=i)
        day = ts.replace(hour=0, minute=0, second=0, microsecond=0)
        by_day[day] = equity
    day_closes = [by_day[d] for d in sorted(by_day)]
    if len(day_closes) < 2:
        return []
    out: list[float] = []
    for prev, cur in zip(day_closes, day_closes[1:]):
        out.append((cur - prev) / prev if prev else 0.0)
    return out


def score_equity_histories(
    items: list[dict[str, Any]],
    *,
    now: Optional[datetime] = None,
) -> list[MinerScore]:
    now = now or datetime.now(timezone.utc)
    scored: list[tuple[str, float, MinerScore]] = []
    for item in items:
        hotkey = str(item.get("hotkey") or "")
        if not hotkey:
            continue
        initial = _f(item.get("initial_funds") or "10000")
        current = _f(item.get("current_equity") or initial)
        series_raw = item.get("equity_data") or []
        closes = _closes_from_equity_data(series_raw) if series_raw else [initial, current]
        start = _parse_dt(item.get("start_time"))
        registered = _parse_dt(item.get("registered_at")) or now
        last_accepted = _parse_dt(item.get("last_accepted_command_at"))
        daily_risk = _f(item.get("daily_risk_percent") or "0") / 100.0
        # Prefer API account PnL when provided (already marked-to-market).
        if item.get("pnl_percent") is not None:
            account_return = _f(item.get("pnl_percent")) / 100.0
        else:
            account_return = (current / initial) - 1 if initial else 0.0
        daily_returns = _daily_returns_from_equity(closes, start)
        components = compute_components(
            closes,
            daily_returns,
            current_equity=current,
            account_return=account_return,
            latest_daily_risk=daily_risk,
            last_accepted=last_accepted,
            registered_at=registered,
            generated_at=now,
            initial_balance=initial,
        )
        ohlc_dd = _max_drawdown_from_ohlc(series_raw) if series_raw else 0.0
        api_max_risk = _f(item.get("max_risk_percent") or "0") / 100.0
        api_drawdown = _f(item.get("drawdown_percent") or "0") / 100.0
        components["max_drawdown_30"] = max(
            float(components["max_drawdown_30"]), ohlc_dd, api_max_risk, api_drawdown
        )
        components["api_pnl_percent"] = _f(item.get("pnl_percent") or account_return * 100)
        components["api_max_risk_percent"] = _f(item.get("max_risk_percent") or "0")
        components["api_drawdown_percent"] = _f(item.get("drawdown_percent") or "0")
        components["api_daily_pnl_percent"] = _f(item.get("daily_pnl_percent") or "0")
        components["registered_at"] = registered.isoformat()
        components["running_seconds"] = int(item.get("running_seconds") or 0)
        components["open_position_count"] = int(item.get("open_position_count") or 0)

        uid = item.get("miner_uid")
        try:
            miner_uid = int(uid) if uid is not None else None
        except (TypeError, ValueError):
            miner_uid = None
        eligible = components["raw_score"] > 0 and not components["eliminated"]
        row = MinerScore(
            hotkey=hotkey,
            miner_uid=miner_uid,
            raw_score=float(components["raw_score"]),
            weight=0.0,
            eligible=eligible,
            reason=components.get("reason"),
            components=components,
        )
        scored.append((hotkey, row.raw_score, row))

    weights = allocate_weights([(h, s) for h, s, _ in scored if s > 0])
    out: list[MinerScore] = []
    for hotkey, raw, row in scored:
        row.weight = float(weights.get(hotkey, 0.0))
        row.eligible = raw > 0 and row.reason is None
        out.append(row)
    out.sort(key=lambda r: (-r.raw_score, r.hotkey))
    return out


def plan_weights_from_scores(
    scores: list[MinerScore],
    hotkeys: list[str],
    *,
    policy: str = SAFE_NO_WEIGHT_POLICY,
) -> WeightPlan:
    index = {hk: i for i, hk in enumerate(hotkeys)}
    bound: list[tuple[int, float]] = []
    seen: set[int] = set()
    for row in scores:
        if not row.eligible or row.weight <= 0:
            continue
        uid = None
        if row.miner_uid is not None and 0 <= row.miner_uid < len(hotkeys):
            if hotkeys[row.miner_uid] == row.hotkey or row.hotkey not in index:
                uid = row.miner_uid
        if uid is None and row.hotkey in index:
            uid = index[row.hotkey]
        if uid is None or uid in seen:
            continue
        seen.add(uid)
        bound.append((uid, row.weight))

    if not bound:
        return WeightPlan(
            uids=[],
            weights=[],
            skip_set_weights=(policy == "skip"),
            reason="no_eligible_miners",
        )

    total = sum(w for _, w in bound)
    return WeightPlan(
        uids=[u for u, _ in bound],
        weights=[w / total for _, w in bound],
        skip_set_weights=False,
        reason="ok",
    )

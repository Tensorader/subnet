"""Validator-local scoring (tas-score/1.2.0) over API miner performance."""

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
IDLE_GRACE = timedelta(hours=3)
IDLE_DECAY_WINDOW = timedelta(hours=8)
# Ignore float dust smaller than one part in 100 million of funds.
SAMPLE_EPS = 1e-8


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


def idle_decay_factor(idle_for: Optional[timedelta]) -> float:
    """Linear decay from 1 at the end of a 3 hour grace to 0 over the next 8 hours.

    ``None`` means an opened position is held, so the score is not decayed.
    """
    if idle_for is None or idle_for <= IDLE_GRACE:
        return 1.0
    if idle_for >= IDLE_GRACE + IDLE_DECAY_WINDOW:
        return 0.0
    elapsed = (idle_for - IDLE_GRACE).total_seconds()
    return 1.0 - elapsed / IDLE_DECAY_WINDOW.total_seconds()


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def _return_samples(realized_return: float, unrealized_return: float) -> list[float]:
    """Non-zero realized and open-book returns. Zeros are not wins or losses."""
    return [r for r in (realized_return, unrealized_return) if abs(r) > SAMPLE_EPS]


def compute_components(
    *,
    initial_funds: float,
    equity: float,
    realized_pnl: float,
    max_risk_percent: float,
    drawdown_percent: float = 0.0,
    daily_pnl_percent: float = 0.0,
    daily_risk_percent: float = 0.0,
    funds_ema: Optional[float] = None,
    last_accepted: Optional[datetime],
    registered_at: datetime,
    generated_at: datetime,
    position_open: bool = False,
    idle_since: Optional[datetime] = None,
) -> dict[str, Any]:
    """Score one miner from account performance, not from an equity-bar series.

    Percent arguments are percent points (``25`` means 25%).
    """
    initial = initial_funds
    unrealized = equity - initial - realized_pnl
    if initial:
        realized_return = realized_pnl / initial
        unrealized_return = unrealized / initial
        pnl_30 = realized_return + unrealized_return
    else:
        realized_return = 0.0
        unrealized_return = 0.0
        pnl_30 = 0.0

    dd_30 = max(max_risk_percent, drawdown_percent, 0.0) / 100.0
    samples = _return_samples(realized_return, unrealized_return)
    if samples:
        wins = sum(1 for r in samples if r > 0)
        win_rate_30 = wins / len(samples)
        gross_gain = sum(max(r, 0.0) for r in samples)
        gross_loss = sum(abs(min(r, 0.0)) for r in samples)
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

    ema = initial if funds_ema is None else funds_ema
    consistency_30 = (ema - initial) / initial if initial else 0.0
    trend_30 = daily_pnl_percent / 100.0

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

    ema_return = consistency_30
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
    if equity <= 0 or pnl_30 <= -1:
        eliminated = True
        reason = "ruin"
    elif daily_risk_percent / 100.0 > 0.25:
        eliminated = True
        reason = "daily_risk"
    elif inactive:
        eliminated = True
        reason = "inactivity"

    if position_open or idle_since is None:
        idle_for = None
    else:
        idle_for = generated_at - idle_since
        if idle_for < timedelta(0):
            idle_for = timedelta(0)
    decay = idle_decay_factor(idle_for)

    if eliminated:
        raw_score = 0.0
    else:
        raw_score = max(ema_multiplier * score_30, 0.0) * decay
        if decay == 0.0:
            raw_score = 0.0
            reason = "idle"
    return {
        "pnl_30": pnl_30,
        "realized_return": realized_return,
        "unrealized_return": unrealized_return,
        "max_drawdown_30": dd_30,
        "max_risk_percent": max_risk_percent,
        "drawdown_percent": drawdown_percent,
        "daily_pnl_percent": daily_pnl_percent,
        "daily_risk_percent": daily_risk_percent,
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
        "idle_decay": decay,
        "idle_hours": 0.0 if idle_for is None else idle_for.total_seconds() / 3600.0,
        "raw_score": raw_score,
        "scoring_version": SCORING_VERSION,
    }


def allocate_weights(raw_scores: list[tuple[str, float]]) -> dict[str, float]:
    """Weight each eligible miner by its share of the positive raw-score sum."""
    eligible = [(h, s) for h, s in raw_scores if s > 0]
    total = sum(s for _, s in eligible)
    if total <= 0:
        return {}
    return {h: s / total for h, s in eligible}


def score_miner_performance(
    items: list[dict[str, Any]],
    *,
    now: Optional[datetime] = None,
) -> list[MinerScore]:
    """Score ``GET /v1/miners`` rows. Equity candle history is ignored."""
    now = now or datetime.now(timezone.utc)
    scored: list[tuple[str, float, MinerScore]] = []
    for item in items:
        hotkey = str(item.get("hotkey") or "")
        if not hotkey:
            continue
        initial = _f(item.get("initial_funds") or "10000")
        equity = _f(item.get("equity") or item.get("current_equity") or initial)
        realized = _f(item.get("realized_pnl") or "0")
        registered = _parse_dt(item.get("registered_at")) or now
        last_accepted = _parse_dt(item.get("last_accepted_command_at"))
        position_open = int(item.get("opened_position_count") or 0) > 0
        idle_since = _parse_dt(item.get("idle_since")) or _parse_dt(
            item.get("last_position_closed_at")
        )
        if idle_since is None:
            idle_since = registered
        components = compute_components(
            initial_funds=initial,
            equity=equity,
            realized_pnl=realized,
            max_risk_percent=_f(item.get("max_risk_percent") or "0"),
            drawdown_percent=_f(item.get("drawdown_percent") or "0"),
            daily_pnl_percent=_f(item.get("daily_pnl_percent") or "0"),
            daily_risk_percent=_f(item.get("daily_risk_percent") or "0"),
            funds_ema=_f(item.get("funds_ema_1d") or initial),
            last_accepted=last_accepted,
            registered_at=registered,
            generated_at=now,
            position_open=position_open,
            idle_since=idle_since,
        )
        components["registered_at"] = registered.isoformat()
        components["running_seconds"] = int(item.get("running_seconds") or 0)
        components["open_position_count"] = int(item.get("open_position_count") or 0)
        components["opened_position_count"] = int(item.get("opened_position_count") or 0)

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

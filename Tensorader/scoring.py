"""Validator-local scoring (tas-score/1.5.0) over API miner performance."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from Tensorader.const import (
    BURN_UID,
    MAX_DRAWDOWN_ELIMINATION_PERCENT,
    SAFE_NO_WEIGHT_POLICY,
    SCORING_VERSION,
    WEIGHTED_TOP_MINERS,
)
from Tensorader.strategy_similarity import (
    apply_strategy_similarity,
    parse_strategy_opens,
)

# Score is zero until the neuron has been registered this long.
WARMUP = timedelta(hours=1)
# π = max(pnl, 0) / (max(pnl, 0) + PNL_HALF). +25% pnl → 0.5.
PNL_HALF = 0.25
# Win rate is shrunk toward 16 imaginary trades at 50%. Used directly as ω.
WIN_PRIOR_WINS = 8.0
WIN_PRIOR_TRADES = 16.0
# γ = n / (n + SAMPLE_PRIOR). Ten closes → 0.5.
SAMPLE_PRIOR = 10.0
# ε = avg / (avg + EDGE_HALF). avg is pnl / n. 0.1% return per sample → 0.5.
EDGE_HALF = 0.001
# φ_dd hits 0 at a 20% peak-to-equity drawdown. φ_risk hits 0 at 15% today.
DRAWDOWN_CAP = 0.20
DAILY_RISK_CAP = 0.15
# Flat book: δ = exp(−t / 1h). A filled position keeps δ = 1.
IDLE_TAU = timedelta(hours=1)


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


logger = logging.getLogger(__name__)


def _f(value: Decimal | float | str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"non-finite number: {value!r}")
    return parsed


def _miner_ema(item: dict[str, Any], fallback: float, *keys: str) -> float:
    """Read a funds EMA, accepting the previous ``ema_*`` field name."""
    for key in keys:
        value = item.get(key)
        if value is not None and value != "":
            return _f(value)
    return fallback


def _count(value: Any) -> int:
    try:
        parsed = int(value or 0)
    except (TypeError, ValueError):
        return 0
    return max(0, parsed)


def idle_decay_factor(idle_for: Optional[timedelta]) -> float:
    """Exponential decay while flat. ``None`` means a filled position is held.

    There is no grace period. One hour flat leaves ``1/e`` of the score.
    A non-positive gap keeps the full factor.
    """
    if idle_for is None or idle_for <= timedelta(0):
        return 1.0
    return math.exp(-idle_for.total_seconds() / IDLE_TAU.total_seconds())


def _parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    if value.endswith("Z"):
        value = value[:-1] + "+00:00"
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def is_drawdown_eliminated(max_risk_percent: float, drawdown_percent: float = 0.0) -> bool:
    """True when max drawdown is above MAX_DRAWDOWN_ELIMINATION_PERCENT (percent units)."""
    return max(float(max_risk_percent or 0.0), float(drawdown_percent or 0.0)) > MAX_DRAWDOWN_ELIMINATION_PERCENT


def compute_components(
    *,
    initial_funds: float,
    equity: float,
    realized_pnl: float,
    max_risk_percent: float,
    drawdown_percent: float = 0.0,
    daily_pnl_percent: float = 0.0,
    daily_risk_percent: float = 0.0,
    funds_ema_1d: Optional[float] = None,
    funds_ema_1h_9: Optional[float] = None,
    funds_ema_1h_26: Optional[float] = None,
    funds_ema_4h_9: Optional[float] = None,
    funds_ema_4h_26: Optional[float] = None,
    last_accepted: Optional[datetime],
    registered_at: datetime,
    generated_at: datetime,
    position_open: bool = False,
    idle_since: Optional[datetime] = None,
    closed_trade_count: int = 0,
    winning_trade_count: int = 0,
) -> dict[str, Any]:
    """Score one miner from account performance, not from an equity-bar series.

    Percent arguments are percent points (``25`` means 25%).

    Raw score is the product of profit, shrunk win rate, sample size, edge
    (return per sample), drawdown, today's risk, idle decay, and originality
    (strategy-similarity). It is 0 during the first hour after registration
    and on ruin. ``funds_ema_4h_9`` and ``funds_ema_4h_26`` are EMA 9 and
    EMA 26 of equity on the 4h bars, including the bar still forming. They
    are score inputs recorded on the snapshot, as are ``funds_ema_1d``,
    ``funds_ema_1h_9``, ``funds_ema_1h_26``, and ``last_accepted``.
    ``phi_originality``
    defaults to 1 here; callers may multiply a
    cross-miner plagiarism factor afterward.
    """
    initial = initial_funds
    unrealized = equity - initial - realized_pnl
    if initial:
        realized_return = realized_pnl / initial
        unrealized_return = unrealized / initial
        pnl = realized_return + unrealized_return
    else:
        realized_return = 0.0
        unrealized_return = 0.0
        pnl = 0.0

    closed_n = _count(closed_trade_count)
    win_n = min(_count(winning_trade_count), closed_n)
    samples = closed_n
    sample_wins = win_n
    # Every filled position is one sample. Tiny underwater bags still count.
    if position_open:
        samples += 1
        if unrealized_return > 0:
            sample_wins += 1
    win_rate = (sample_wins + WIN_PRIOR_WINS) / (samples + WIN_PRIOR_TRADES)
    # Soft consistency: shrunk win rate in (0, 1]. No hard zero at 50%.
    phi_win = win_rate
    phi_sample = samples / (samples + SAMPLE_PRIOR)
    phi_pnl = max(pnl, 0.0) / (max(pnl, 0.0) + PNL_HALF)
    # Anti-churn: many trades with little account progress score near 0.
    avg_return = max(pnl, 0.0) / max(samples, 1)
    phi_edge = avg_return / (avg_return + EDGE_HALF)

    drawdown = max(max_risk_percent, drawdown_percent, 0.0) / 100.0
    daily_risk = max(daily_risk_percent, 0.0) / 100.0
    phi_drawdown = max(0.0, 1.0 - drawdown / DRAWDOWN_CAP) ** 2
    phi_risk = max(0.0, 1.0 - daily_risk / DAILY_RISK_CAP) ** 2

    age = generated_at - registered_at
    if age < timedelta(0):
        age = timedelta(0)
    eliminated = False
    reason = None
    if equity <= 0 or pnl <= -1:
        eliminated = True
        reason = "ruin"
    elif is_drawdown_eliminated(max_risk_percent, drawdown_percent):
        eliminated = True
        reason = "max_drawdown"
    elif age < WARMUP:
        eliminated = True
        reason = "warmup"

    if position_open:
        idle_for = None
    else:
        anchor = idle_since or registered_at
        idle_for = generated_at - anchor
        if idle_for < timedelta(0):
            idle_for = timedelta(0)
    decay = idle_decay_factor(idle_for)

    phi_originality = 1.0
    if eliminated:
        raw_score = 0.0
    else:
        raw_score = (
            phi_pnl
            * phi_win
            * phi_sample
            * phi_edge
            * phi_drawdown
            * phi_risk
            * decay
            * phi_originality
        )

    command_age = None
    if last_accepted is not None:
        command_age = max(0.0, (generated_at - last_accepted).total_seconds() / 3600.0)

    def recorded_ema(value: Optional[float]) -> float:
        return initial if value is None else value

    return {
        "pnl": pnl,
        "realized_return": realized_return,
        "unrealized_return": unrealized_return,
        "max_drawdown": drawdown,
        "max_risk_percent": max_risk_percent,
        "drawdown_percent": drawdown_percent,
        "daily_pnl_percent": daily_pnl_percent,
        "daily_risk_percent": daily_risk_percent,
        "closed_trade_count": closed_n,
        "winning_trade_count": win_n,
        "closed_samples": samples,
        "winning_samples": sample_wins,
        "win_rate": win_rate,
        "avg_return": avg_return,
        "phi_pnl": phi_pnl,
        "phi_win": phi_win,
        "phi_sample": phi_sample,
        "phi_edge": phi_edge,
        "phi_drawdown": phi_drawdown,
        "phi_risk": phi_risk,
        "phi_originality": phi_originality,
        "similarity_score": 0.0,
        "similarity_matched": 0,
        "similar_to": None,
        "similarity_confidence": 0.0,
        "funds_ema_1d": recorded_ema(funds_ema_1d),
        "funds_ema_1h_9": recorded_ema(funds_ema_1h_9),
        "funds_ema_1h_26": recorded_ema(funds_ema_1h_26),
        "funds_ema_4h_9": recorded_ema(funds_ema_4h_9),
        "funds_ema_4h_26": recorded_ema(funds_ema_4h_26),
        "hours_since_command": command_age,
        "eliminated": eliminated,
        "reason": reason,
        "idle_decay": decay,
        "idle_hours": 0.0 if idle_for is None else idle_for.total_seconds() / 3600.0,
        "raw_score": raw_score,
        "scoring_version": SCORING_VERSION,
    }


def apply_originality_penalties(
    rows: list[tuple[str, float, MinerScore]],
    opens_by_hotkey: dict[str, list],
    trusted: frozenset[str] | set[str] = frozenset(),
) -> None:
    """Multiply each row's raw score by the cross-miner originality factor.

    Hotkeys in ``trusted`` (cleared by a subnet admin, flagged
    ``copy_trading_trusted`` by the API) keep factor 1. They still count as
    possible leaders for everyone else.
    """
    factors = apply_strategy_similarity(opens_by_hotkey)
    for idx, (hotkey, raw, row) in enumerate(rows):
        meta = factors.get(hotkey) or {}
        detected = float(meta.get("phi_originality", 1.0))
        is_trusted = hotkey in trusted
        phi = 1.0 if is_trusted else detected
        row.components["phi_originality"] = phi
        row.components["phi_originality_detected"] = detected
        row.components["copy_trading_trusted"] = is_trusted
        row.components["similarity_score"] = float(meta.get("similarity_score", 0.0))
        row.components["similarity_matched"] = int(meta.get("similarity_matched", 0))
        row.components["similar_to"] = meta.get("similar_to")
        row.components["similarity_confidence"] = float(
            meta.get("similarity_confidence", 0.0)
        )
        if row.components.get("eliminated") or raw <= 0:
            continue
        new_raw = float(raw) * phi
        row.components["raw_score"] = new_raw
        row.raw_score = new_raw
        rows[idx] = (hotkey, new_raw, row)


def mark_coldkey_duplicates(rows: list[tuple[str, float, MinerScore]]) -> None:
    """Only the best hotkey on a coldkey stays eligible.

    The winner is the highest raw score, then the lexicographically smaller
    hotkey. Mining-stop rows are left eligible so every miner can tie.
    A missing coldkey does not merge the hotkey with anyone else.
    """
    best: dict[str, tuple[float, str]] = {}
    for hotkey, raw, row in rows:
        if row.components.get("mining_stop"):
            continue
        if raw <= 0 or row.reason:
            continue
        coldkey = str(row.components.get("coldkey") or "") or hotkey
        current = best.get(coldkey)
        if current is None or raw > current[0] or (raw == current[0] and hotkey < current[1]):
            best[coldkey] = (raw, hotkey)
    for hotkey, raw, row in rows:
        if row.components.get("mining_stop"):
            continue
        if raw <= 0 or row.reason:
            continue
        coldkey = str(row.components.get("coldkey") or "") or hotkey
        if best[coldkey][1] != hotkey:
            row.reason = "coldkey"
            row.components["reason"] = "coldkey"


def allocate_weights(
    raw_scores: list[tuple[str, float]], *, top_n: int = WEIGHTED_TOP_MINERS
) -> dict[str, float]:
    """Weight the top ``top_n`` miners (raw score desc, then hotkey) by their
    share of the top-N raw-score sum. Everyone else, and any s <= 0, gets 0."""
    eligible = sorted(((h, s) for h, s in raw_scores if s > 0), key=lambda x: (-x[1], x[0]))
    eligible = eligible[: max(top_n, 0)]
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
    opens_by_hotkey: dict[str, list] = {}
    trusted: set[str] = set()
    for item in items:
        try:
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
                funds_ema_1d=_miner_ema(item, initial, "funds_ema_1d"),
                funds_ema_1h_9=_miner_ema(item, initial, "funds_ema_1h_9", "ema_1h_9"),
                funds_ema_1h_26=_miner_ema(item, initial, "funds_ema_1h_26", "ema_1h_26"),
                funds_ema_4h_9=_miner_ema(item, initial, "funds_ema_4h_9", "ema_4h_9"),
                funds_ema_4h_26=_miner_ema(item, initial, "funds_ema_4h_26", "ema_4h_26"),
                last_accepted=last_accepted,
                registered_at=registered,
                generated_at=now,
                position_open=position_open,
                idle_since=idle_since,
                closed_trade_count=_count(item.get("closed_trade_count")),
                winning_trade_count=_count(item.get("winning_trade_count")),
            )
            components["registered_at"] = registered.isoformat()
            components["running_seconds"] = int(item.get("running_seconds") or 0)
            components["open_position_count"] = int(item.get("open_position_count") or 0)
            components["opened_position_count"] = int(item.get("opened_position_count") or 0)
            components["coldkey"] = str(item.get("coldkey") or "")
            components["mining_stop"] = bool(item.get("mining_stop"))
            # The API flags eliminated miners too. Trust the flag even if this
            # row's drawdown fields were reset (it is permanent on the API side).
            if item.get("eliminated") is True and not components["eliminated"]:
                components["eliminated"] = True
                components["reason"] = str(item.get("eliminated_reason") or "max_drawdown")
                components["raw_score"] = 0.0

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
            opens_by_hotkey[hotkey] = parse_strategy_opens(item.get("strategy_opens"))
            # The API flags miners an admin cleared of copy trading.
            if item.get("copy_trading_trusted") is True:
                trusted.add(hotkey)
        except (TypeError, ValueError, ArithmeticError, AttributeError) as exc:
            # One malformed row must not take down the validator: skip it.
            logger.warning("skipping malformed miner row hotkey=%r: %s", item.get("hotkey") if isinstance(item, dict) else None, exc)
            continue

    apply_originality_penalties(scored, opens_by_hotkey, trusted)
    mark_coldkey_duplicates(scored)
    weights = allocate_weights(
        [(h, s) for h, s, row in scored if s > 0 and row.reason is None]
    )
    out: list[MinerScore] = []
    for hotkey, raw, row in scored:
        row.weight = float(weights.get(hotkey, 0.0))
        row.eligible = raw > 0 and row.reason is None
        out.append(row)
    out.sort(key=lambda r: (-r.raw_score, r.hotkey))
    return out


def mining_stopped(items: list[dict[str, Any]], health: Optional[dict[str, Any]] = None) -> bool:
    """True when the API says mining is stopped (``/healthz`` or any miner row)."""
    if isinstance(health, dict) and health.get("mining_stop") is True:
        return True
    return any(isinstance(item, dict) and item.get("mining_stop") is True for item in items)


def plan_burn_weights(n: int, *, burn_uid: int = BURN_UID) -> WeightPlan:
    """Weight 1 on ``burn_uid`` and 0 on every other UID (mining_stop)."""
    if not 0 <= burn_uid < n:
        return WeightPlan(uids=[], weights=[], skip_set_weights=True, reason="burn_uid_missing")
    return WeightPlan(uids=[burn_uid], weights=[1.0], skip_set_weights=False, reason="mining_stop_burn")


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
            # Trust the API's uid only when the chain agrees on who holds it:
            # a re-registered uid must not inherit the previous miner's score.
            if hotkeys[row.miner_uid] == row.hotkey:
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

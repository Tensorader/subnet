"""Validator-local scoring (tas-score/1.8.0) over API miner performance."""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from Tensorader.const import (
    MAX_DRAWDOWN_ELIMINATION_PERCENT,
    MINING_STOP_COLDKEY,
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
# Performance = 15-day window (main) + all-time EMA (smaller). Weights sum to 1.
WINDOW_WEIGHT = 0.7
EMA_WEIGHT = 0.3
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


def _opt_f(value: Any) -> Optional[float]:
    return None if value is None or value == "" else _f(value)


def _window_value(item: dict[str, Any], name: str, previous: str) -> Any:
    """Read a 15-day window field, accepting the previous ``*_7d`` wire name."""
    if item.get(name) is not None:
        return item[name]
    return item.get(previous)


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


def _horizon(ret: float, closed: int, wins: int, position_open: bool, open_win: bool) -> dict[str, float]:
    """Performance over one horizon: profit × win rate × sample size × edge."""
    samples = closed
    sample_wins = min(wins, closed)
    # Every filled position is one sample. Tiny underwater bags still count.
    if position_open:
        samples += 1
        sample_wins += int(open_win)
    gain = max(ret, 0.0)
    # Soft consistency: shrunk win rate in (0, 1]. No hard zero at 50%.
    phi_win = (sample_wins + WIN_PRIOR_WINS) / (samples + WIN_PRIOR_TRADES)
    phi_sample = samples / (samples + SAMPLE_PRIOR)
    phi_pnl = gain / (gain + PNL_HALF)
    # Anti-churn: many trades with little account progress score near 0.
    avg_return = gain / max(samples, 1)
    phi_edge = avg_return / (avg_return + EDGE_HALF)
    return {
        "samples": samples,
        "wins": sample_wins,
        "avg_return": avg_return,
        "phi_pnl": phi_pnl,
        "phi_win": phi_win,
        "phi_sample": phi_sample,
        "phi_edge": phi_edge,
        "performance": phi_pnl * phi_win * phi_sample * phi_edge,
    }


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
    equity_15d_ago: Optional[float] = None,
    closed_trade_count_15d: Optional[int] = None,
    winning_trade_count_15d: Optional[int] = None,
) -> dict[str, Any]:
    """Score one miner from account performance, not from an equity-bar series.

    Percent arguments are percent points (``25`` means 25%).

    Performance is measured on two horizons, each the product of profit,
    shrunk win rate, sample size, and edge (return per sample):

    * 15-day window (weight 0.7): equity now against ``equity_15d_ago``, with
      the closes of the last 15 days.
    * all-time EMA (weight 0.3): ``funds_ema_1d`` against initial funds, with
      every close.

    Raw score is their weighted sum times drawdown, today's risk, idle decay,
    and originality (strategy-similarity). It is 0 during the first hour after
    registration and on ruin. The other ``funds_ema_*`` values and
    ``last_accepted`` are only recorded on the snapshot. ``phi_originality``
    defaults to 1 here; callers may multiply a cross-miner plagiarism factor
    afterward.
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
    # Rows that omit the 15-day fields score on lifetime figures.
    if closed_trade_count_15d is None:
        closed_15d, win_15d = closed_n, win_n
    else:
        closed_15d = _count(closed_trade_count_15d)
        win_15d = min(_count(winning_trade_count_15d), closed_15d)
    base_15d = initial if equity_15d_ago is None else equity_15d_ago
    return_15d = (equity - base_15d) / base_15d if base_15d > 0 else 0.0
    ema_all_time = initial if funds_ema_1d is None else funds_ema_1d
    ema_return = (ema_all_time - initial) / initial if initial else 0.0

    open_win = unrealized_return > 0
    window = _horizon(return_15d, closed_15d, win_15d, position_open, open_win)
    all_time = _horizon(ema_return, closed_n, win_n, position_open, open_win)
    performance = (
        WINDOW_WEIGHT * window["performance"] + EMA_WEIGHT * all_time["performance"]
    )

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
            performance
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
        "closed_trade_count_15d": closed_15d,
        "winning_trade_count_15d": win_15d,
        "equity_15d_ago": base_15d,
        "return_15d": return_15d,
        "ema_return": ema_return,
        "performance": performance,
        "performance_15d": window["performance"],
        "performance_all_time": all_time["performance"],
        # Factors of the 15-day window; *_all_time are the EMA horizon's.
        "closed_samples": window["samples"],
        "winning_samples": window["wins"],
        "win_rate": window["phi_win"],
        "avg_return": window["avg_return"],
        "phi_pnl": window["phi_pnl"],
        "phi_win": window["phi_win"],
        "phi_sample": window["phi_sample"],
        "phi_edge": window["phi_edge"],
        "phi_pnl_all_time": all_time["phi_pnl"],
        "phi_win_all_time": all_time["phi_win"],
        "phi_sample_all_time": all_time["phi_sample"],
        "phi_edge_all_time": all_time["phi_edge"],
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


def is_reserved_coldkey(coldkey: str) -> bool:
    """True for the coldkey that never receives weight while mining is running."""
    return coldkey == MINING_STOP_COLDKEY


def score_miner_performance(
    items: list[dict[str, Any]],
    *,
    now: Optional[datetime] = None,
    coldkey_by_hotkey: Optional[dict[str, str]] = None,
) -> list[MinerScore]:
    """Score ``GET /v1/miners`` rows.

    ``equity`` is the API's current equity: it already includes open positions,
    so nothing here fetches them. Equity candle history is ignored.
    ``coldkey_by_hotkey`` is the metagraph coldkey for each hotkey. The
    reserved coldkey keeps its raw score and receives weight 0.
    """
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
                equity_15d_ago=_opt_f(_window_value(item, "equity_15d_ago", "equity_7d_ago")),
                closed_trade_count_15d=_window_value(
                    item, "closed_trade_count_15d", "closed_trade_count_7d"
                ),
                winning_trade_count_15d=_window_value(
                    item, "winning_trade_count_15d", "winning_trade_count_7d"
                ),
            )
            components["registered_at"] = registered.isoformat()
            components["running_seconds"] = int(item.get("running_seconds") or 0)
            components["open_position_count"] = int(item.get("open_position_count") or 0)
            components["opened_position_count"] = int(item.get("opened_position_count") or 0)
            # Chain coldkey wins when the metagraph has this hotkey. The
            # reserved coldkey is zeroed from that identity, not a stale row.
            chain_coldkey = str((coldkey_by_hotkey or {}).get(hotkey) or "")
            components["coldkey"] = chain_coldkey or str(item.get("coldkey") or "")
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
    # The reserved coldkey is scored with everyone else, then paid nothing,
    # and it does not occupy one of the top-N slots.
    weights = allocate_weights(
        [
            (h, s)
            for h, s, row in scored
            if s > 0
            and row.reason is None
            and not is_reserved_coldkey(str(row.components.get("coldkey") or ""))
        ]
    )
    out: list[MinerScore] = []
    for hotkey, raw, row in scored:
        reserved = is_reserved_coldkey(str(row.components.get("coldkey") or ""))
        row.weight = 0.0 if reserved else float(weights.get(hotkey, 0.0))
        row.eligible = (not reserved) and raw > 0 and row.reason is None
        out.append(row)
    out.sort(key=lambda r: (-r.raw_score, r.hotkey))
    return out


def mining_stopped(items: list[dict[str, Any]], health: Optional[dict[str, Any]] = None) -> bool:
    """True when the API says mining is stopped (``/healthz`` or any miner row)."""
    if isinstance(health, dict) and health.get("mining_stop") is True:
        return True
    return any(isinstance(item, dict) and item.get("mining_stop") is True for item in items)


def plan_mining_stop_weights(
    neurons: list[Any],
    *,
    coldkey: str = MINING_STOP_COLDKEY,
) -> WeightPlan:
    """mining_stop: weight 1 on miner UIDs of ``coldkey``, 0 on every other miner.

    ``neurons`` are metagraph neurons (``uid``, ``coldkey``, ``validator_permit``).
    A neuron with a validator permit is not a miner, so it stays at 0 even when
    it shares ``coldkey``. Several miner UIDs on that coldkey split 1 equally.
    If none are registered, ``set_weights`` is skipped.
    """
    miner_uids: list[int] = []
    for neuron in neurons:
        if bool(getattr(neuron, "validator_permit", False)):
            continue
        if str(getattr(neuron, "coldkey", "") or "") != coldkey:
            continue
        uid = int(neuron.uid)
        if uid not in miner_uids:
            miner_uids.append(uid)
    miner_uids.sort()
    if not miner_uids:
        return WeightPlan(
            uids=[],
            weights=[],
            skip_set_weights=True,
            reason="mining_stop_miner_missing",
        )
    share = 1.0 / len(miner_uids)
    return WeightPlan(
        uids=miner_uids,
        weights=[share] * len(miner_uids),
        skip_set_weights=False,
        reason="mining_stop",
    )


def plan_weights_from_scores(
    scores: list[MinerScore],
    hotkeys: list[str],
    *,
    policy: str = SAFE_NO_WEIGHT_POLICY,
    coldkeys: Optional[list[str]] = None,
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
        # Chain coldkey is authoritative: a reserved miner stays at weight 0
        # even if the performance row omitted it.
        if (
            coldkeys is not None
            and uid < len(coldkeys)
            and is_reserved_coldkey(str(coldkeys[uid] or ""))
        ):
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

"""Lead/lag strategy similarity for plagiarism penalties (tas-score).

Compares compact open fingerprints across miners. A miner whose opens
repeatedly match an earlier peer (same pair/side/leverage/size, within a
short lag) is treated as a follower and receives ``phi_originality < 1``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Optional

# Need this many opens before a miner can be judged a copycat.
MIN_OPENS = 8
# Match rate soft floor / hard ceiling for the originality curve.
SIM_SOFT = 0.50
SIM_HARD = 0.85
# Full penalty only once this many opens matched a leader.
MIN_MATCHES_FOR_FULL = 12
# Follower must open after the leader by at least this lag.
LAG_MIN_SECONDS = 2.0
# Matches beyond this lag are ignored (not treated as copy trading).
LAG_MAX_SECONDS = 15.0 * 60.0
# Size (exposure fraction) relative tolerance.
SIZE_REL_TOL = 0.25
# Leverage may differ by at most this many turns.
LEVERAGE_TOL = 1
# Keep the newest N opens in the public fingerprint.
STRATEGY_OPEN_LIMIT = 100


@dataclass(frozen=True)
class StrategyOpen:
    t: datetime
    pair: str
    side: str
    leverage: int
    size: float


def _parse_dt(value: Any) -> Optional[datetime]:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        text = str(value)
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def strategy_open_from_dict(row: dict[str, Any]) -> Optional[StrategyOpen]:
    t = _parse_dt(row.get("t") or row.get("open_time") or row.get("order_time"))
    pair = str(row.get("pair") or "").strip().upper()
    side = str(row.get("side") or "").strip().lower()
    if t is None or not pair or side not in {"long", "short"}:
        return None
    try:
        leverage = int(row.get("lev") if row.get("lev") is not None else row.get("leverage") or 0)
        size = float(row.get("size") or 0.0)
    except (TypeError, ValueError):
        return None
    if leverage <= 0 or size <= 0:
        return None
    return StrategyOpen(t=t, pair=pair, side=side, leverage=leverage, size=size)


def parse_strategy_opens(rows: Any) -> list[StrategyOpen]:
    if not isinstance(rows, list):
        return []
    opens: list[StrategyOpen] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        parsed = strategy_open_from_dict(row)
        if parsed is not None:
            opens.append(parsed)
    opens.sort(key=lambda item: item.t)
    return opens[-STRATEGY_OPEN_LIMIT:]


def strategy_opens_from_positions(
    positions: Any,
    *,
    initial_funds: float,
    limit: int = STRATEGY_OPEN_LIMIT,
) -> list[dict[str, Any]]:
    """Build the public fingerprint list from in-memory position state."""
    initial = float(initial_funds or 0.0)
    rows: list[StrategyOpen] = []
    values = positions.values() if hasattr(positions, "values") else positions
    for pos in values:
        status = getattr(pos, "status", None)
        if status not in {"opened", "closed", "liquidated"}:
            continue
        t = getattr(pos, "open_time", None) or getattr(pos, "order_time", None)
        parsed_t = _parse_dt(t)
        if parsed_t is None:
            continue
        pair = str(getattr(pos, "pair", "") or "").strip().upper()
        side_obj = getattr(pos, "side", None)
        side = str(getattr(side_obj, "value", side_obj) or "").strip().lower()
        try:
            leverage = int(getattr(pos, "leverage", 0) or 0)
            margin = float(getattr(pos, "reserved_margin", 0) or 0)
        except (TypeError, ValueError):
            continue
        if not pair or side not in {"long", "short"} or leverage <= 0 or margin <= 0:
            continue
        size = (margin * leverage) / initial if initial > 0 else 0.0
        if size <= 0:
            continue
        rows.append(
            StrategyOpen(
                t=parsed_t,
                pair=pair,
                side=side,
                leverage=leverage,
                size=size,
            )
        )
    rows.sort(key=lambda item: item.t)
    trimmed = rows[-limit:]
    return [
        {
            "t": item.t.isoformat().replace("+00:00", "Z"),
            "pair": item.pair,
            "side": item.side,
            "lev": item.leverage,
            "size": round(item.size, 6),
        }
        for item in trimmed
    ]


def _opens_similar(leader: StrategyOpen, follower: StrategyOpen) -> bool:
    if leader.pair != follower.pair or leader.side != follower.side:
        return False
    if abs(leader.leverage - follower.leverage) > LEVERAGE_TOL:
        return False
    denom = max(leader.size, follower.size, 1e-12)
    return abs(leader.size - follower.size) / denom <= SIZE_REL_TOL


def follower_match_rate(
    leader: list[StrategyOpen],
    follower: list[StrategyOpen],
) -> tuple[float, int]:
    """Share of follower opens that match a prior leader open inside the lag window."""
    if not follower or not leader:
        return 0.0, 0
    matched = 0
    lead_i = 0
    for f_open in follower:
        while lead_i < len(leader) and leader[lead_i].t <= f_open.t:
            lead_i += 1
        # Candidates are leaders that opened before the follower.
        window_end = lead_i
        found = False
        j = window_end - 1
        while j >= 0:
            lag = (f_open.t - leader[j].t).total_seconds()
            if lag > LAG_MAX_SECONDS:
                break
            if lag >= LAG_MIN_SECONDS and _opens_similar(leader[j], f_open):
                found = True
                break
            j -= 1
        if found:
            matched += 1
    return matched / len(follower), matched


def originality_from_match_rate(match_rate: float, matched: int) -> float:
    if match_rate <= SIM_SOFT or matched <= 0:
        return 1.0
    span = max(SIM_HARD - SIM_SOFT, 1e-9)
    excess = min(1.0, max(0.0, (match_rate - SIM_SOFT) / span))
    confidence = min(1.0, matched / float(MIN_MATCHES_FOR_FULL))
    penalty = excess * confidence
    # Squared soft cut, same shape family as drawdown/risk factors.
    return max(0.0, 1.0 - penalty) ** 2


def apply_strategy_similarity(
    opens_by_hotkey: dict[str, list[StrategyOpen]],
) -> dict[str, dict[str, Any]]:
    """Return per-hotkey originality metadata and ``phi_originality``.

    Only the probable follower is penalized: the peer with the higher
    lagged match rate against the other, when that rate clears ``SIM_SOFT``
    and the miner has enough opens.
    """
    hotkeys = list(opens_by_hotkey.keys())
    out: dict[str, dict[str, Any]] = {
        hk: {
            "phi_originality": 1.0,
            "similarity_score": 0.0,
            "similarity_matched": 0,
            "similar_to": None,
            "similarity_confidence": 0.0,
        }
        for hk in hotkeys
    }
    for i, follower_hk in enumerate(hotkeys):
        follower_opens = opens_by_hotkey.get(follower_hk) or []
        if len(follower_opens) < MIN_OPENS:
            continue
        best_rate = 0.0
        best_matched = 0
        best_leader: Optional[str] = None
        for j, leader_hk in enumerate(hotkeys):
            if i == j:
                continue
            leader_opens = opens_by_hotkey.get(leader_hk) or []
            if len(leader_opens) < MIN_OPENS:
                continue
            rate_f, matched_f = follower_match_rate(leader_opens, follower_opens)
            rate_l, _ = follower_match_rate(follower_opens, leader_opens)
            # Require asymmetric lag evidence: follower copies leader more
            # than the reverse, so two coincident strategies are not both cut.
            if rate_f < SIM_SOFT or rate_f < rate_l:
                continue
            if rate_f > best_rate or (
                rate_f == best_rate
                and (
                    matched_f > best_matched
                    or (matched_f == best_matched and (best_leader is None or leader_hk < best_leader))
                )
            ):
                best_rate = rate_f
                best_matched = matched_f
                best_leader = leader_hk
        if best_leader is None:
            continue
        phi = originality_from_match_rate(best_rate, best_matched)
        confidence = min(1.0, best_matched / float(MIN_MATCHES_FOR_FULL))
        out[follower_hk] = {
            "phi_originality": phi,
            "similarity_score": best_rate,
            "similarity_matched": best_matched,
            "similar_to": best_leader,
            "similarity_confidence": confidence,
        }
    return out

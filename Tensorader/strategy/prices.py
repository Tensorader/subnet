from __future__ import annotations

import asyncio
import json
import logging
import math
from decimal import Decimal, ROUND_DOWN

logger = logging.getLogger(__name__)

BINANCE_WS_BASE = "wss://stream.binance.com:9443/ws"
_MAX_SPREAD_RATIO = Decimal("0.05")  # reject absurd bookTicker spreads


def fetch_binance_price(symbol: str = "BTCUSDT", timeout: float = 10.0) -> str:
    """
    Fetch the latest mid price for ``symbol`` from Binance spot websocket (bookTicker).

    Connects, reads one tick, then closes. Returns an 8-decimal price string.
    """
    stream = symbol.lower()
    url = f"{BINANCE_WS_BASE}/{stream}@bookTicker"

    async def _once() -> str:
        import websockets

        async with websockets.connect(url, open_timeout=timeout) as ws:
            raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
        data = json.loads(raw)
        tick_symbol = str(data.get("s") or "").upper()
        if tick_symbol and tick_symbol != symbol.upper():
            raise ValueError(f"Unexpected symbol {tick_symbol!r}, wanted {symbol!r}")
        bid = Decimal(str(data["b"]))
        ask = Decimal(str(data["a"]))
        if bid <= 0 or ask <= 0 or ask < bid:
            raise ValueError(f"Invalid bid/ask for {symbol}: bid={bid} ask={ask}")
        mid = (bid + ask) / Decimal("2")
        if not math.isfinite(float(mid)) or mid <= 0:
            raise ValueError(f"Non-finite mid price for {symbol}: {mid}")
        spread_ratio = (ask - bid) / mid
        if spread_ratio > _MAX_SPREAD_RATIO:
            raise ValueError(
                f"Spread too wide for {symbol}: bid={bid} ask={ask} ratio={spread_ratio}"
            )
        return f"{mid.quantize(Decimal('0.00000001'), rounding=ROUND_DOWN)}"

    try:
        return asyncio.run(_once())
    except Exception:
        logger.exception("Failed to fetch Binance price for %s", symbol)
        raise

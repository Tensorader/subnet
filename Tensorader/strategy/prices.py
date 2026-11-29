from __future__ import annotations

import json
import logging
import math
import os
import uuid
from decimal import Decimal, ROUND_DOWN

import requests

logger = logging.getLogger(__name__)

# Same hosts as the API feed (settings.binance_rest_bases / binance_ws_urls).
# binance.com returns HTTP 451 from US and other restricted regions, so the
# API prefers Binance.US REST (TENSORADER_FEED_PREFER_REST).
_DEFAULT_REST_BASES = (
    "https://api.binance.us",
    "https://api1.binance.us",
    "https://api2.binance.us",
)
_DEFAULT_WS_URLS = (
    "wss://ws-api.binance.us:443/ws-api/v3",
    "wss://ws-api.binance.us:9443/ws-api/v3",
    "wss://ws-api.binance.us/ws-api/v3",
)
_MAX_SPREAD_RATIO = Decimal("0.05")


def _csv_env(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    values = tuple(part.strip().rstrip("/") for part in raw.split(",") if part.strip())
    return values or default


def _prefer_rest() -> bool:
    raw = (os.environ.get("TENSORADER_FEED_PREFER_REST") or "true").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def _quantize(price: Decimal) -> str:
    if not math.isfinite(float(price)) or price <= 0:
        raise ValueError(f"Non-finite price: {price}")
    return f"{price.quantize(Decimal('0.00000001'), rounding=ROUND_DOWN)}"


def _mid_from_bid_ask(symbol: str, bid: Decimal, ask: Decimal) -> str:
    if bid <= 0 or ask <= 0 or ask < bid:
        raise ValueError(f"Invalid bid/ask for {symbol}: bid={bid} ask={ask}")
    mid = (bid + ask) / Decimal("2")
    spread_ratio = (ask - bid) / mid
    if spread_ratio > _MAX_SPREAD_RATIO:
        raise ValueError(
            f"Spread too wide for {symbol}: bid={bid} ask={ask} ratio={spread_ratio}"
        )
    return _quantize(mid)


def _price_from_ticker_row(symbol: str, row: dict) -> str:
    tick_symbol = str(row.get("symbol") or "").upper()
    if tick_symbol and tick_symbol != symbol.upper():
        raise ValueError(f"Unexpected symbol {tick_symbol!r}, wanted {symbol!r}")
    if "bidPrice" in row and "askPrice" in row:
        return _mid_from_bid_ask(
            symbol, Decimal(str(row["bidPrice"])), Decimal(str(row["askPrice"]))
        )
    if "price" in row:
        return _quantize(Decimal(str(row["price"])))
    raise ValueError(f"No price in Binance ticker for {symbol}: {row!r}")


def _rest_get(base: str, path: str, symbol: str, timeout: float) -> requests.Response:
    return requests.get(
        f"{base}{path}",
        params={"symbol": symbol.upper()},
        timeout=timeout,
    )


def _fetch_rest(symbol: str, base: str, timeout: float) -> str:
    """One-shot quote: bookTicker mid, else last price. Same paths as the API feed."""
    book = _rest_get(base, "/api/v3/ticker/bookTicker", symbol, timeout)
    if book.status_code == 451:
        raise RuntimeError(f"server rejected REST connection: HTTP 451 ({base})")
    if book.status_code < 400:
        return _price_from_ticker_row(symbol, book.json())

    price = _rest_get(base, "/api/v3/ticker/price", symbol, timeout)
    if price.status_code == 451:
        raise RuntimeError(f"server rejected REST connection: HTTP 451 ({base})")
    if price.status_code >= 400:
        raise RuntimeError(
            f"{base} ticker failed book={book.status_code} price={price.status_code}"
        )
    return _price_from_ticker_row(symbol, price.json())


async def _fetch_ws_api(symbol: str, url: str, timeout: float) -> str:
    """Spot WS API `ticker.book` / `ticker.price`, same request shape as the API feed."""
    import asyncio
    import websockets

    async with websockets.connect(url, open_timeout=timeout, ping_interval=20, ping_timeout=20) as ws:
        last_error = "no ticker response"
        for method in ("ticker.book", "ticker.price"):
            await ws.send(
                json.dumps(
                    {
                        "id": str(uuid.uuid4()),
                        "method": method,
                        "params": {"symbol": symbol.upper()},
                    }
                )
            )
            raw = await asyncio.wait_for(ws.recv(), timeout=timeout)
            payload = json.loads(raw)
            if payload.get("status") != 200:
                last_error = f"{method} status={payload.get('status')} error={payload.get('error')}"
                continue
            result = payload.get("result") or {}
            if isinstance(result, list):
                result = next(
                    (row for row in result if str(row.get("symbol", "")).upper() == symbol.upper()),
                    result[0] if result else {},
                )
            return _price_from_ticker_row(symbol, result)
        raise RuntimeError(last_error)


def fetch_binance_price(symbol: str = "BTCUSDT", timeout: float = 10.0) -> str:
    """
    Latest BTC (or other) price, fetched the same way as the API market feed.

    REST bookTicker on Binance.US first (``TENSORADER_FEED_PREFER_REST``), then
    the Spot WS API (``ticker.book`` / ``ticker.price``) if every REST base fails.
    Returns an 8-decimal string (book mid, or last price when the book is absent).
    """
    import asyncio

    errors: list[str] = []
    rest_bases = _csv_env("TENSORADER_BINANCE_REST_BASES", _DEFAULT_REST_BASES)
    ws_urls = _csv_env("TENSORADER_BINANCE_WS_URLS", _DEFAULT_WS_URLS)
    prefer_rest = _prefer_rest()

    def _try_rest() -> str | None:
        for base in rest_bases:
            try:
                price = _fetch_rest(symbol, base, timeout)
                logger.debug("Binance price %s via REST %s", symbol, base)
                return price
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{base}: {exc}")
                logger.debug("Binance REST %s failed: %s", base, exc)
        return None

    async def _try_ws() -> str | None:
        for url in ws_urls:
            try:
                price = await _fetch_ws_api(symbol, url, timeout)
                logger.debug("Binance price %s via WS API %s", symbol, url)
                return price
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{url}: {exc}")
                logger.debug("Binance WS API %s failed: %s", url, exc)
        return None

    price: str | None = None
    if prefer_rest:
        price = _try_rest()
        if price is None and ws_urls:
            price = asyncio.run(_try_ws())
    else:
        if ws_urls:
            price = asyncio.run(_try_ws())
        if price is None:
            price = _try_rest()

    if price is not None:
        return price

    logger.error("Failed to fetch Binance price for %s (%s)", symbol, "; ".join(errors))
    raise RuntimeError(f"Failed to fetch Binance price for {symbol}")

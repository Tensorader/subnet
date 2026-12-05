from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from decimal import Decimal, ROUND_DOWN

import requests

logger = logging.getLogger(__name__)

# Binance.US market-data streams (push-based, no request weight / rate limit).
# binance.com returns HTTP 451 from US and other restricted regions.
_DEFAULT_STREAM_URLS = (
    "wss://stream.binance.us:9443/ws",
    "wss://stream.binance.us:443/ws",
)
# REST is only a last-resort fallback when the stream has no usable quote.
_DEFAULT_REST_BASES = (
    "https://api.binance.us",
    "https://api1.binance.us",
    "https://api2.binance.us",
)
_MAX_SPREAD_RATIO = Decimal("0.05")
_RECONNECT_MIN_DELAY = 1.0
_RECONNECT_MAX_DELAY = 30.0


def _csv_env(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    values = tuple(part.strip().rstrip("/") for part in raw.split(",") if part.strip())
    return values or default


def _bool_env(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return default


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
    tick_symbol = str(row.get("symbol") or row.get("s") or "").upper()
    if tick_symbol and tick_symbol != symbol.upper():
        raise ValueError(f"Unexpected symbol {tick_symbol!r}, wanted {symbol!r}")
    # REST bookTicker shape
    if "bidPrice" in row and "askPrice" in row:
        return _mid_from_bid_ask(
            symbol, Decimal(str(row["bidPrice"])), Decimal(str(row["askPrice"]))
        )
    # Stream @bookTicker shape: {"u":..,"s":"BTCUSDT","b":"bid","B":"qty","a":"ask","A":"qty"}
    if "b" in row and "a" in row:
        return _mid_from_bid_ask(symbol, Decimal(str(row["b"])), Decimal(str(row["a"])))
    if "price" in row:
        return _quantize(Decimal(str(row["price"])))
    raise ValueError(f"No price in Binance ticker for {symbol}: {row!r}")


class _BookTickerStream:
    """
    Background subscription to ``<symbol>@bookTicker`` on the Binance.US market
    stream. Keeps the latest mid price in memory; reconnects with backoff
    (Binance drops stream connections every 24h). Ping/pong is handled by the
    websockets library.
    """

    def __init__(self, symbol: str, urls: tuple[str, ...]):
        self.symbol = symbol.upper()
        self._urls = urls
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._price: str | None = None
        self._updated_at = 0.0
        self._connected = False
        self._last_error: str | None = None
        self._thread = threading.Thread(
            target=self._run, name=f"binance-stream-{self.symbol}", daemon=True
        )
        self._thread.start()

    def _set_price(self, price: str) -> None:
        with self._lock:
            self._price = price
            self._updated_at = time.monotonic()
        self._ready.set()

    def snapshot(self) -> tuple[str | None, float, bool]:
        """(price, age_seconds, connected)."""
        with self._lock:
            age = time.monotonic() - self._updated_at if self._price else math.inf
            return self._price, age, self._connected

    @property
    def last_error(self) -> str | None:
        return self._last_error

    def wait(self, timeout: float) -> bool:
        return self._ready.wait(timeout)

    def _run(self) -> None:
        from websockets.sync.client import connect

        stream = f"{self.symbol.lower()}@bookTicker"
        delay = _RECONNECT_MIN_DELAY
        idx = 0
        while True:
            url = f"{self._urls[idx % len(self._urls)]}/{stream}"
            try:
                with connect(url, open_timeout=10, ping_interval=20, ping_timeout=20) as ws:
                    logger.info("Binance stream connected: %s", url)
                    with self._lock:
                        self._connected = True
                    delay = _RECONNECT_MIN_DELAY
                    for raw in ws:
                        try:
                            payload = json.loads(raw)
                            if isinstance(payload, dict) and "data" in payload:
                                payload = payload["data"]  # combined-stream envelope
                            self._set_price(_price_from_ticker_row(self.symbol, payload))
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("Binance stream bad message %r: %s", raw, exc)
            except Exception as exc:  # noqa: BLE001
                self._last_error = f"{url}: {exc}"
                logger.warning("Binance stream %s disconnected: %s", url, exc)
            finally:
                with self._lock:
                    self._connected = False
            idx += 1
            time.sleep(delay)
            delay = min(delay * 2, _RECONNECT_MAX_DELAY)


_streams: dict[str, _BookTickerStream] = {}
_streams_lock = threading.Lock()


def _get_stream(symbol: str) -> _BookTickerStream:
    key = symbol.upper()
    with _streams_lock:
        stream = _streams.get(key)
        if stream is None:
            urls = _csv_env("TENSORADER_BINANCE_STREAM_URLS", _DEFAULT_STREAM_URLS)
            stream = _BookTickerStream(key, urls)
            _streams[key] = stream
        return stream


def _fetch_rest(symbol: str, base: str, timeout: float) -> str:
    resp = requests.get(
        f"{base}/api/v3/ticker/bookTicker",
        params={"symbol": symbol.upper()},
        timeout=timeout,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"{base} bookTicker HTTP {resp.status_code}")
    return _price_from_ticker_row(symbol, resp.json())


# Prices pushed by the Tensorader API over /v1/ws/miner: the exact mark/book the
# API fills and scores against. Preferred over a direct exchange quote, which
# can come from a different venue or market (the API may run on futures).
_server_prices: dict[str, tuple[dict, float]] = {}
_server_lock = threading.Lock()
_SERVER_PRICE_MAX_AGE = 5.0


def publish_server_price(frame: dict) -> None:
    """Record a ``{"type": "price", ...}`` frame from the API stream."""
    pair = str(frame.get("pair") or "").upper()
    if not pair:
        return
    with _server_lock:
        _server_prices[pair] = (dict(frame), time.monotonic())


def server_price(symbol: str, max_age: float = _SERVER_PRICE_MAX_AGE) -> str | None:
    """The API's current price for ``symbol`` (book mid, else mark), if fresh."""
    with _server_lock:
        entry = _server_prices.get(symbol.upper())
    if entry is None:
        return None
    frame, received = entry
    if time.monotonic() - received > max_age or frame.get("fresh") is False:
        return None
    try:
        if frame.get("bid") and frame.get("ask"):
            return _mid_from_bid_ask(symbol, Decimal(frame["bid"]), Decimal(frame["ask"]))
        if frame.get("mark"):
            return _quantize(Decimal(frame["mark"]))
    except (ArithmeticError, ValueError):
        return None
    return None


def fetch_price(symbol: str = "BTCUSDT", timeout: float = 10.0) -> str:
    """Price to trade on: the Tensorader API's own price when the miner stream
    is connected (``TENSORADER_PRICE_SOURCE=server``, default), else Binance."""
    source = (os.environ.get("TENSORADER_PRICE_SOURCE") or "server").strip().lower()
    if source != "binance":
        price = server_price(symbol)
        if price is not None:
            return price
    return fetch_binance_price(symbol, timeout=timeout)


def fetch_binance_price(symbol: str = "BTCUSDT", timeout: float = 10.0) -> str:
    """
    Latest price for ``symbol`` from the Binance.US ``@bookTicker`` websocket stream.

    The first call starts a background stream for the symbol and waits up to
    ``timeout`` for the first quote; later calls return the cached quote with no
    network request, so there is no rate limit to hit. Returns an 8-decimal
    string (book mid).

    A quote is used while the stream is connected, or if it is younger than
    ``TENSORADER_PRICE_MAX_AGE`` seconds (default 30). Otherwise, if
    ``TENSORADER_PRICE_REST_FALLBACK`` is enabled (default true), a single REST
    bookTicker request is made as a last resort.
    """
    stream = _get_stream(symbol)
    stream.wait(timeout)

    max_age = _float_env("TENSORADER_PRICE_MAX_AGE", 30.0)
    price, age, connected = stream.snapshot()
    if price is not None and (connected or age <= max_age):
        return price

    errors = [f"stream: {stream.last_error or 'no quote'} (age={age:.1f}s)"]
    if _bool_env("TENSORADER_PRICE_REST_FALLBACK", True):
        for base in _csv_env("TENSORADER_BINANCE_REST_BASES", _DEFAULT_REST_BASES):
            try:
                rest_price = _fetch_rest(symbol, base, timeout)
                logger.info("Binance price %s via REST fallback %s", symbol, base)
                return rest_price
            except Exception as exc:  # noqa: BLE001
                errors.append(f"{base}: {exc}")

    logger.error("Failed to fetch Binance price for %s (%s)", symbol, "; ".join(errors))
    raise RuntimeError(f"Failed to fetch Binance price for {symbol}")

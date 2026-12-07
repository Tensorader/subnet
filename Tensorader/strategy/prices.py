"""Miner-side market data: Hyperliquid perp best bid/ask over the websocket.

The Tensorader API prices every miner's orders from the Hyperliquid perp
(engine pair ``BTCUSDT`` = Hyperliquid coin ``BTC``) and does not publish
prices to miners. Strategies read the same venue here.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from decimal import ROUND_DOWN, Decimal

import requests

logger = logging.getLogger(__name__)

_DEFAULT_WS_URL = "wss://api.hyperliquid.xyz/ws"
_DEFAULT_INFO_URL = "https://api.hyperliquid.xyz/info"
_MAX_SPREAD_RATIO = Decimal("0.05")
_RECONNECT_MIN_DELAY = 1.0
_RECONNECT_MAX_DELAY = 15.0
# The server drops sockets idle for 60s; ping well inside that.
_PING_SECONDS = 20.0
# bbo pushes several times a second on BTC: silence this long is a dead socket.
_IDLE_TIMEOUT_SECONDS = 10.0
_QUOTE_SUFFIXES = ("USDT", "USDC", "USD", "-PERP", "PERP")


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


def coin_for_symbol(symbol: str) -> str:
    """Hyperliquid perp coin for an engine pair: ``BTCUSDT`` -> ``BTC``."""
    upper = symbol.strip().upper()
    for suffix in _QUOTE_SUFFIXES:
        if upper.endswith(suffix) and len(upper) > len(suffix):
            return upper[: -len(suffix)]
    return upper


def _quantize(price: Decimal) -> str:
    if not math.isfinite(float(price)) or price <= 0:
        raise ValueError(f"Non-finite price: {price}")
    return f"{price.quantize(Decimal('0.00000001'), rounding=ROUND_DOWN)}"


def _mid_from_bid_ask(coin: str, bid: Decimal, ask: Decimal) -> str:
    if bid <= 0 or ask <= 0 or ask < bid:
        raise ValueError(f"Invalid bid/ask for {coin}: bid={bid} ask={ask}")
    mid = (bid + ask) / Decimal("2")
    spread_ratio = (ask - bid) / mid
    if spread_ratio > _MAX_SPREAD_RATIO:
        raise ValueError(f"Spread too wide for {coin}: bid={bid} ask={ask} ratio={spread_ratio}")
    return _quantize(mid)


def price_from_bbo(coin: str, payload: dict) -> str | None:
    """Book mid from a ``bbo`` channel message, or None for other messages."""
    if payload.get("channel") != "bbo":
        return None
    data = payload.get("data") or {}
    if str(data.get("coin", "")).upper() != coin.upper():
        return None
    levels = data.get("bbo") or []
    if len(levels) != 2 or not levels[0] or not levels[1]:
        raise ValueError(f"One-sided book for {coin}: {levels!r}")
    return _mid_from_bid_ask(coin, Decimal(str(levels[0]["px"])), Decimal(str(levels[1]["px"])))


class _BboStream:
    """
    Background subscription to the Hyperliquid ``bbo`` channel for one coin.
    Keeps the latest book mid in memory and reconnects with backoff.
    """

    def __init__(self, coin: str, url: str):
        self.coin = coin.upper()
        self._url = url
        self._lock = threading.Lock()
        self._ready = threading.Event()
        self._price: str | None = None
        self._updated_at = 0.0
        self._connected = False
        self._last_error: str | None = None
        self._thread = threading.Thread(target=self._run, name=f"hyperliquid-bbo-{self.coin}", daemon=True)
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

    def _session(self) -> None:
        from websockets.sync.client import connect

        with connect(self._url, open_timeout=10, ping_interval=None, max_size=2**20) as ws:
            ws.send(json.dumps({"method": "subscribe", "subscription": {"type": "bbo", "coin": self.coin}}))
            logger.info("Hyperliquid bbo stream connected: %s %s", self._url, self.coin)
            with self._lock:
                self._connected = True
            next_ping = time.monotonic() + _PING_SECONDS
            last_data = time.monotonic()
            while True:
                now = time.monotonic()
                timeout = max(0.05, min(next_ping, last_data + _IDLE_TIMEOUT_SECONDS) - now)
                try:
                    raw = ws.recv(timeout=timeout)
                except TimeoutError:
                    raw = None
                now = time.monotonic()
                if now >= next_ping:
                    ws.send(json.dumps({"method": "ping"}))
                    next_ping = now + _PING_SECONDS
                if raw is None:
                    if now - last_data > _IDLE_TIMEOUT_SECONDS:
                        raise RuntimeError(f"no bbo data for {_IDLE_TIMEOUT_SECONDS:.0f}s")
                    continue
                try:
                    price = price_from_bbo(self.coin, json.loads(raw))
                except Exception as exc:  # noqa: BLE001
                    logger.debug("Hyperliquid bad bbo message %r: %s", raw, exc)
                    continue
                if price is not None:
                    last_data = now
                    self._set_price(price)

    def _run(self) -> None:
        delay = _RECONNECT_MIN_DELAY
        while True:
            try:
                self._session()
            except Exception as exc:  # noqa: BLE001
                self._last_error = f"{self._url}: {exc}"
                logger.warning("Hyperliquid bbo stream %s disconnected: %s", self.coin, exc)
            finally:
                with self._lock:
                    if self._connected:
                        delay = _RECONNECT_MIN_DELAY  # it worked: fresh outage
                    self._connected = False
            time.sleep(delay)
            delay = min(delay * 2, _RECONNECT_MAX_DELAY)


_streams: dict[str, _BboStream] = {}
_streams_lock = threading.Lock()


def _get_stream(coin: str) -> _BboStream:
    key = coin.upper()
    with _streams_lock:
        stream = _streams.get(key)
        if stream is None:
            url = (os.environ.get("TENSORADER_HL_WS_URL") or _DEFAULT_WS_URL).strip()
            stream = _BboStream(key, url)
            _streams[key] = stream
        return stream


def _fetch_rest(coin: str, timeout: float) -> str:
    """Last resort: one ``allMids`` request (book mid per coin)."""
    url = (os.environ.get("TENSORADER_HL_INFO_URL") or _DEFAULT_INFO_URL).strip()
    resp = requests.post(url, json={"type": "allMids"}, timeout=timeout)
    if resp.status_code >= 400:
        raise RuntimeError(f"allMids HTTP {resp.status_code}")
    mid = (resp.json() or {}).get(coin.upper())
    if mid is None:
        raise RuntimeError(f"allMids has no {coin.upper()}")
    return _quantize(Decimal(str(mid)))


def fetch_price(symbol: str = "BTCUSDT", timeout: float = 10.0) -> str:
    """Price to trade on, from the miner's own market data (Hyperliquid perp).

    The Tensorader API does not publish prices to miners.
    """
    return fetch_hyperliquid_price(symbol, timeout=timeout)


def fetch_hyperliquid_price(symbol: str = "BTCUSDT", timeout: float = 10.0) -> str:
    """
    Latest book mid for ``symbol`` from the Hyperliquid ``bbo`` websocket.

    ``symbol`` is the engine pair (``BTCUSDT``) or the coin (``BTC``). The first
    call starts a background stream for the coin and waits up to ``timeout``
    for the first quote; later calls return the cached quote with no network
    request. Returns an 8-decimal string.

    A quote is used while the stream is connected, or if it is younger than
    ``TENSORADER_PRICE_MAX_AGE`` seconds (default 30). Otherwise, if
    ``TENSORADER_PRICE_REST_FALLBACK`` is enabled (default true), one
    ``allMids`` REST request is made as a last resort.
    """
    coin = coin_for_symbol(symbol)
    stream = _get_stream(coin)
    stream.wait(timeout)

    max_age = _float_env("TENSORADER_PRICE_MAX_AGE", 30.0)
    price, age, connected = stream.snapshot()
    if price is not None and (connected or age <= max_age):
        return price

    errors = [f"stream: {stream.last_error or 'no quote'} (age={age:.1f}s)"]
    if _bool_env("TENSORADER_PRICE_REST_FALLBACK", True):
        try:
            rest_price = _fetch_rest(coin, timeout)
            logger.info("Hyperliquid price %s via allMids REST fallback", coin)
            return rest_price
        except Exception as exc:  # noqa: BLE001
            errors.append(f"rest: {exc}")

    logger.error("Failed to fetch Hyperliquid price for %s (%s)", coin, "; ".join(errors))
    raise RuntimeError(f"Failed to fetch Hyperliquid price for {coin}")

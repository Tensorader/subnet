"""WebSocket clients for the Tensorader API.

* :class:`MinerStream` — ``/v1/ws/miner``. One authenticated connection per
  miner: the API pushes this miner's own order/position events (never prices
  or other miners' data) and accepts signed position commands. Replaces polling
  ``GET /v1/positions/{id}/events`` (which counts against the REST rate limit).
* :class:`LeaderboardStream` — ``/v1/ws/miners?strategy_opens=1``. Miner
  performance rows with ``strategy_opens`` for validators, kept current in
  memory. The first frame authenticates the validator hotkey.

Both run in a daemon thread and reconnect with backoff. Callers fall back to
REST while a stream is down.
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
import uuid
import zlib
from typing import Any, Optional
from urllib.parse import urlparse, urlunparse

logger = logging.getLogger(__name__)

_RECONNECT_MIN = 1.0
_RECONNECT_MAX = 30.0
REQUEST_TIMEOUT_SECONDS = 15.0
# Events for orders the miner is not tracking yet (a fill can arrive just
# before the submit reply that names the order). Bounded.
_MAX_ORPHAN_ORDERS = 256


def ws_url(api_base: str, path: str) -> str:
    """``https://host/api/v1`` + ``/ws/miner`` -> ``wss://host/api/v1/ws/miner``."""
    parsed = urlparse(api_base.rstrip("/"))
    scheme = {"https": "wss", "http": "ws"}.get(parsed.scheme, parsed.scheme)
    path_part, _, query = path.partition("?")
    return urlunparse((scheme, parsed.netloc, parsed.path + path_part, "", query, ""))


# Decompressed size cap for one leaderboard frame (gzip-bomb guard).
MAX_FRAME_BYTES = 256 * 1024 * 1024


def _gunzip_bounded(raw: bytes, limit: int = MAX_FRAME_BYTES) -> Optional[bytes]:
    """Gunzip ``raw``; None when the output would exceed ``limit`` bytes."""
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    out = inflater.decompress(raw, limit)
    if inflater.unconsumed_tail:
        return None
    return out


class StreamClosed(ConnectionError):
    pass


def auth_frame(client, path: str) -> str:  # noqa: ANN001
    """Signed first frame for an authenticated socket (``GET <path>``, empty body).

    ``client`` is a :class:`Tensorader.client.TensoraderAPIClient`; its signer
    and clock offset are reused, so WebSocket and REST calls sign identically.
    """
    from Tensorader.client import build_signed_message, new_uuid

    timestamp = client._timestamp()  # noqa: SLF001 — shared clock offset
    nonce = new_uuid()
    message = build_signed_message(
        contract_version=client.contract_version,
        method="GET",
        path=client._sign_path(path),  # noqa: SLF001
        timestamp=timestamp,
        nonce=nonce,
        idempotency_key="",
        body=b"",
    )
    return json.dumps(
        {
            "type": "auth",
            "contract": client.contract_version,
            "hotkey": client.hotkey,
            "timestamp": timestamp,
            "nonce": nonce,
            "signature": client.sign_fn(message),
        }
    )


class _Base:
    name = "tensorader-stream"

    def __init__(self, url: str) -> None:
        self.url = url
        self._ws = None
        self._ws_lock = threading.Lock()
        self._stop = threading.Event()
        self._connected = threading.Event()
        self.last_error: Optional[str] = None
        self._thread = threading.Thread(target=self._run, name=self.name, daemon=True)

    def start(self) -> "_Base":
        self._thread.start()
        return self

    def close(self) -> None:
        self._stop.set()
        with self._ws_lock:
            ws = self._ws
        if ws is not None:
            try:
                ws.close()
            except Exception:  # noqa: BLE001
                pass

    @property
    def connected(self) -> bool:
        return self._connected.is_set()

    def wait_connected(self, timeout: float) -> bool:
        return self._connected.wait(timeout)

    def _run(self) -> None:
        from websockets.sync.client import connect

        delay = _RECONNECT_MIN
        while not self._stop.is_set():
            try:
                with connect(
                    self.url, open_timeout=15, ping_interval=20, ping_timeout=20,
                    max_size=64 * 2**20,
                ) as ws:
                    with self._ws_lock:
                        self._ws = ws
                    if self._on_open(ws):
                        delay = _RECONNECT_MIN
                        for raw in ws:
                            self._on_message(raw)
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("%s disconnected (%s); retry in %.0fs", self.name, self.last_error, delay)
            finally:
                with self._ws_lock:
                    self._ws = None
                self._connected.clear()
                self._on_close()
            if self._stop.wait(delay):
                break
            delay = min(delay * 2, _RECONNECT_MAX)

    # hooks
    def _on_open(self, ws) -> bool:  # noqa: ANN001
        self._connected.set()
        return True

    def _on_message(self, raw: str | bytes) -> None:
        raise NotImplementedError

    def _on_close(self) -> None:
        pass


class MinerStream(_Base):
    """Authenticated ``/v1/ws/miner`` connection for one miner hotkey.

    ``client`` is a :class:`Tensorader.client.TensoraderAPIClient`; its signer
    and clock offset are reused, so WebSocket and REST calls sign identically.
    """

    name = "tensorader-miner-stream"

    def __init__(self, client) -> None:  # noqa: ANN001
        super().__init__(ws_url(client.base_url, "/ws/miner"))
        self.client = client
        self.events: "queue.Queue[dict]" = queue.Queue()
        self._pending: dict[str, tuple[threading.Event, list]] = {}
        self._pending_lock = threading.Lock()
        self._send_lock = threading.Lock()
        self._resync = threading.Event()
        self.miner_id: Optional[str] = None
        self.initial_orders: list[dict] = []
        self.eliminated = False

    # ------------------------------------------------------------ connection

    def _on_open(self, ws) -> bool:  # noqa: ANN001
        ws.send(auth_frame(self.client, "/ws/miner"))
        hello = json.loads(ws.recv(timeout=15))
        if hello.get("type") != "hello":
            error = (hello.get("error") or {}) if isinstance(hello, dict) else {}
            self.last_error = f"auth rejected: {error.get('code')}: {error.get('message')}"
            logger.error("Tensorader miner stream %s", self.last_error)
            if error.get("code") == "expired_request":
                self.client.sync_clock()
            if error.get("code") == "miner_eliminated":
                self._eliminated()
            return False
        self.miner_id = hello.get("miner_id")
        logger.info("Tensorader miner stream connected %s miner_id=%s", self.url, self.miner_id)
        self._resync.set()
        self._connected.set()
        return True

    def _eliminated(self) -> None:
        """The API refuses eliminated miners (max drawdown above 10%): stop
        reconnecting. Weight stays 0 for this registration."""
        self.eliminated = True
        self.last_error = "miner eliminated: max drawdown above 10%"
        logger.error("Tensorader miner stream closed: %s; not reconnecting", self.last_error)
        self._stop.set()

    def _on_close(self) -> None:
        with self._pending_lock:
            pending = list(self._pending.values())
            self._pending.clear()
        for done, box in pending:
            box.append(StreamClosed("miner stream disconnected"))
            done.set()

    def _on_message(self, raw: str | bytes) -> None:
        try:
            frame = json.loads(raw)
        except ValueError:
            return
        if not isinstance(frame, dict):
            return
        kind = frame.get("type")
        if kind == "event" and isinstance(frame.get("event"), dict):
            self.events.put(frame["event"])
            return
        if kind == "error" and (frame.get("error") or {}).get("code") == "miner_eliminated":
            self._eliminated()
            return
        req_id = frame.get("id")
        if req_id is not None:
            with self._pending_lock:
                waiter = self._pending.pop(str(req_id), None)
            if waiter is not None:
                done, box = waiter
                box.append(frame)
                done.set()
            return
        if kind == "orders":
            self.initial_orders = list(frame.get("items") or [])
        elif kind == "error":
            logger.warning("Tensorader miner stream error: %s", frame.get("error"))

    # ---------------------------------------------------------------- calls

    def take_resync(self) -> bool:
        """True once after each (re)connect: the caller should backfill events."""
        if self._resync.is_set():
            self._resync.clear()
            return True
        return False

    def drain_events(self) -> list[dict]:
        out: list[dict] = []
        while True:
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                return out

    def request(self, message: dict, timeout: float = REQUEST_TIMEOUT_SECONDS) -> dict:
        """Send one request frame and wait for the reply with the same id."""
        with self._ws_lock:
            ws = self._ws
        if ws is None or not self.connected:
            raise StreamClosed("miner stream not connected")
        req_id = uuid.uuid4().hex
        done = threading.Event()
        box: list = []
        with self._pending_lock:
            self._pending[req_id] = (done, box)
        try:
            with self._send_lock:
                ws.send(json.dumps({**message, "id": req_id}))
        except Exception as exc:  # noqa: BLE001
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise StreamClosed(str(exc)) from exc
        if not done.wait(timeout):
            with self._pending_lock:
                self._pending.pop(req_id, None)
            raise TimeoutError(f"no reply to {message.get('type')} within {timeout:.0f}s")
        result = box[0]
        if isinstance(result, Exception):
            raise result
        return result

    def command(self, headers: dict[str, str], body: bytes) -> tuple[int, dict]:
        """Signed position command. Returns (HTTP-equivalent status, body or error payload)."""
        reply = self.request({"type": "command", "headers": headers, "body": body.decode("utf-8")})
        status = int(reply.get("status") or 500)
        if status < 400:
            return status, reply.get("body") or {}
        return status, {"error": reply.get("error") or {}}

    def order_events(self, order_id: str, after_sequence: int = 0) -> dict:
        reply = self.request({"type": "events", "order_id": order_id, "after_sequence": int(after_sequence)})
        if reply.get("error"):
            raise LookupError(str((reply.get("error") or {}).get("code") or "events_failed"))
        return reply

    def orders(self, status: Optional[list[str]] = None) -> dict:
        return self.request({"type": "orders", "status": list(status or [])})


class LeaderboardStream(_Base):
    """``/v1/ws/miners?strategy_opens=1`` rows for validators.

    The first frame is a signed ``auth`` from the validator hotkey; the API
    sends ``strategy_opens`` only to hotkeys with a validator permit.
    Frames with ``full=false`` carry ``strategy_opens`` only for miners whose
    fingerprint changed; the previous value is kept for the rest.
    """

    name = "tensorader-leaderboard-stream"

    def __init__(self, client) -> None:  # noqa: ANN001
        # gzip frames: compressed once on the server for every subscriber.
        super().__init__(ws_url(client.base_url, "/ws/miners?strategy_opens=1&encoding=gzip"))
        self.client = client
        self._lock = threading.Lock()
        self._rows: list[dict] = []
        self._opens: dict[str, list] = {}
        self._updated_at = 0.0
        self._have_full = False

    def _on_open(self, ws) -> bool:  # noqa: ANN001
        ws.send(auth_frame(self.client, "/ws/miners"))
        self._connected.set()
        return True

    def _on_close(self) -> None:
        with self._lock:
            self._have_full = False

    def _handle_error(self, frame: dict) -> None:
        error = frame.get("error") or {}
        self.last_error = f"auth rejected: {error.get('code')}: {error.get('message')}"
        logger.error("Tensorader leaderboard stream %s", self.last_error)
        if error.get("code") == "expired_request":
            self.client.sync_clock()

    def _on_message(self, raw: str | bytes) -> None:
        try:
            if isinstance(raw, (bytes, bytearray)):
                raw = _gunzip_bounded(bytes(raw))
                if raw is None:
                    logger.warning("Tensorader leaderboard frame dropped: over %s bytes decompressed", MAX_FRAME_BYTES)
                    return
            frame = json.loads(raw)
        except (ValueError, OSError, EOFError, zlib.error):
            return
        if isinstance(frame, dict) and frame.get("type") == "error":
            self._handle_error(frame)
            return
        if not isinstance(frame, dict) or frame.get("type") != "miners":
            return
        rows = frame.get("miners") or []
        full = bool(frame.get("full"))
        with self._lock:
            if full:
                self._opens = {}
            elif not self._have_full:
                return  # a delta without a base is useless; wait for a full frame
            merged: list[dict] = []
            for row in rows:
                mid = row.get("miner_id")
                if "strategy_opens" in row:
                    self._opens[mid] = row["strategy_opens"]
                merged.append({**row, "strategy_opens": self._opens.get(mid, [])})
            present = {row.get("miner_id") for row in rows}
            self._opens = {mid: v for mid, v in self._opens.items() if mid in present}
            self._rows = merged
            self._updated_at = time.monotonic()
            if full:
                self._have_full = True

    def snapshot(self, max_age: float = 15.0) -> Optional[list[dict]]:
        """Latest rows if connected and fresher than ``max_age`` seconds."""
        with self._lock:
            if not self._have_full or time.monotonic() - self._updated_at > max_age:
                return None
            return [dict(row) for row in self._rows]

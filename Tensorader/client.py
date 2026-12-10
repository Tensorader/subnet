from __future__ import annotations

import hashlib
import json
import logging
import time
import uuid
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Optional
from urllib.parse import urlencode, urlparse

import requests

from Tensorader.const import CONTRACT_VERSION

logger = logging.getLogger(__name__)

SignFn = Callable[[str], str]  # message -> lowercase hex signature

# Paths are relative to DEFAULT_API_BASE (.../api/v1).
PATH_POSITIONS = "/positions"
PATH_MINERS = "/miners"
PATH_HEALTHZ = "/healthz"


# Transient API errors that are safe to resend (the command was not recorded).
RETRYABLE_CODES = frozenset({"price_stale", "metagraph_unavailable", "rate_limited"})
# In-call retries for transient submit errors, and the longest wait between them.
SUBMIT_RETRIES = 2
MAX_RETRY_WAIT_SECONDS = 5.0


class TensoraderAPIError(requests.HTTPError):
    """API rejected a request. Carries the API's error ``code`` and ``message``.

    Subclasses ``requests.HTTPError`` so existing ``except HTTPError`` still works.
    """

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        request_id: Optional[str] = None,
        retry_after: Optional[float] = None,
        response: Optional[requests.Response] = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.request_id = request_id
        self.retry_after = retry_after
        super().__init__(f"{code}: {message} (HTTP {status_code})", response=response)

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE_CODES or self.status_code in (502, 503, 504)

    @classmethod
    def from_payload(cls, status_code: int, payload: dict) -> "TensoraderAPIError":
        """Build from a WebSocket ``command_result`` error (same body as REST)."""
        err = (payload or {}).get("error") or {}
        retry_after = err.get("retry_after_seconds")
        return cls(
            status_code,
            str(err.get("code") or "http_error"),
            str(err.get("message") or "request failed"),
            request_id=err.get("request_id"),
            retry_after=float(retry_after) if retry_after is not None else None,
        )

    @classmethod
    def from_response(cls, r: requests.Response) -> "TensoraderAPIError":
        code, message, request_id, retry_after = "http_error", "", None, None
        try:
            err = (r.json() or {}).get("error") or {}
            code = str(err.get("code") or code)
            message = str(err.get("message") or "")
            request_id = err.get("request_id")
            if err.get("retry_after_seconds") is not None:
                retry_after = float(err["retry_after_seconds"])
        except ValueError:
            pass
        if retry_after is None:
            try:
                retry_after = float(r.headers.get("Retry-After", ""))
            except (TypeError, ValueError):
                retry_after = None
        if not message:
            # Avoid logging full server bodies (may echo request details).
            message = (r.text or "")[:200].replace("\n", " ") or r.reason or "request failed"
        return cls(
            r.status_code,
            code,
            message,
            request_id=request_id,
            retry_after=retry_after,
            response=r,
        )


def _path_order(order_id: str) -> str:
    return f"{PATH_POSITIONS}/{order_id}"


def _path_order_events(order_id: str) -> str:
    return f"{PATH_POSITIONS}/{order_id}/events"


def new_uuid() -> str:
    return str(uuid.uuid4())


def format_timestamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def utc_now() -> str:
    return format_timestamp(datetime.now(timezone.utc))


def build_signed_message(
    *,
    contract_version: str,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    idempotency_key: str,
    body: bytes,
) -> str:
    body_hash = hashlib.sha256(body).hexdigest()
    return "\n".join(
        [
            "TENSORADER",
            contract_version,
            method.upper(),
            path,
            timestamp,
            nonce,
            idempotency_key,
            body_hash,
        ]
    )


class TensoraderAPIClient:
    """Signed HTTPS client for Tensorader position commands and public reads.

    Miner rows are created by the API from the subnet metagraph. A miner tracks
    an order by the ``order_id`` returned when the API accepts it, or by
    ``list_orders()``.
    """

    def __init__(
        self,
        base_url: str,
        hotkey: str,
        sign_fn: SignFn,
        *,
        contract_version: str = CONTRACT_VERSION,
        timeout: float = 30.0,
        session: Optional[requests.Session] = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.hotkey = hotkey
        self.sign_fn = sign_fn
        self.contract_version = contract_version
        self.timeout = timeout
        self.session = session or requests.Session()
        # server_utc - local_utc. Applied to signed timestamps so a skewed
        # miner clock still falls inside the API's 30s window.
        self._clock_offset = timedelta(0)
        self._clock_checked = False
        # Optional Tensorader.stream.MinerStream. While connected, position
        # commands go over the WebSocket; REST is the fallback.
        self.stream = None

    def _url(self, path: str) -> str:
        if not path.startswith("/"):
            path = f"/{path}"
        return f"{self.base_url}{path}"

    def _sign_path(self, path: str) -> str:
        """
        HTTP path used in the signed message.

        Public bases often look like ``.../api/v1`` while the app authenticates
        on ``/v1/...`` after a gateway strips the ``/api`` prefix.
        """
        full = urlparse(self._url(path)).path
        if full.startswith("/api/v1/") or full == "/api/v1":
            return full[len("/api") :]
        return full

    def _origin(self) -> str:
        parsed = urlparse(self.base_url)
        return f"{parsed.scheme}://{parsed.netloc}"

    def sync_clock(self) -> None:
        """Align signed timestamps to the API clock using the Date header."""
        self._clock_checked = True
        url = f"{self._origin()}{PATH_HEALTHZ}"
        local_before = datetime.now(timezone.utc)
        try:
            response = self.session.get(
                url,
                headers={"Accept": "application/json"},
                timeout=min(self.timeout, 10.0),
            )
        except requests.RequestException as exc:
            logger.warning("Could not read API clock from %s: %s", url, exc)
            return
        local_after = datetime.now(timezone.utc)
        date_header = response.headers.get("Date")
        if not date_header:
            logger.warning("API response from %s has no Date header", url)
            return
        try:
            server_now = parsedate_to_datetime(date_header).astimezone(timezone.utc)
        except (TypeError, ValueError, IndexError) as exc:
            logger.warning("Unusable API Date header %r: %s", date_header, exc)
            return
        local_mid = local_before + (local_after - local_before) / 2
        self._clock_offset = server_now - local_mid
        skew = self._clock_offset.total_seconds()
        if abs(skew) >= 5:
            logger.warning(
                "Local clock is %.0fs %s the API; signing with the server time",
                abs(skew),
                "behind" if skew > 0 else "ahead of",
            )

    def _timestamp(self) -> str:
        if not self._clock_checked:
            self.sync_clock()
        return format_timestamp(datetime.now(timezone.utc) + self._clock_offset)

    def _headers(
        self,
        method: str,
        path: str,
        body: bytes,
        idempotency_key: Optional[str],
    ) -> dict[str, str]:
        timestamp = self._timestamp()
        nonce = new_uuid()
        key = idempotency_key or ""
        message = build_signed_message(
            contract_version=self.contract_version,
            method=method,
            path=self._sign_path(path),
            timestamp=timestamp,
            nonce=nonce,
            idempotency_key=key,
            body=body,
        )
        signature = self.sign_fn(message)
        headers = {
            "X-Tensorader-Hotkey": self.hotkey,
            "X-Tensorader-Timestamp": timestamp,
            "X-Tensorader-Nonce": nonce,
            "X-Tensorader-Contract": self.contract_version,
            "X-Tensorader-Signature": signature,
            "Content-Type": "application/json",
        }
        if key:
            headers["Idempotency-Key"] = key
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes = b"",
        signed: bool = False,
        idempotency_key: Optional[str] = None,
        idempotent: bool = True,
    ) -> requests.Response:
        url = self._url(path)
        headers = {"Accept": "application/json"}
        if signed:
            headers.update(
                self._headers(
                    method,
                    path,
                    body,
                    (idempotency_key or new_uuid()) if idempotent else None,
                )
            )
        response = self.session.request(
            method, url, data=body or None, headers=headers, timeout=self.timeout
        )
        # Clock moved, or the first sample was stale. Resync once and resign.
        if (
            signed
            and response.status_code == 400
            and "expired_request" in (response.text or "")
        ):
            logger.warning("API rejected the request timestamp; resyncing clock and retrying")
            self.sync_clock()
            headers = {"Accept": "application/json"}
            headers.update(
                self._headers(
                    method,
                    path,
                    body,
                    (idempotency_key or new_uuid()) if idempotent else None,
                )
            )
            response = self.session.request(
                method, url, data=body or None, headers=headers, timeout=self.timeout
            )
        return response

    def health(self) -> dict[str, Any]:
        # healthz lives at host root on the API; fall back to versioned base.
        parsed = urlparse(self.base_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        r = self.session.get(
            f"{origin}{PATH_HEALTHZ}",
            headers={"Accept": "application/json"},
            timeout=self.timeout,
        )
        if r.status_code == 404:
            r = self._request("GET", PATH_HEALTHZ)
        r.raise_for_status()
        return r.json()

    def submit_position(
        self,
        payload: dict[str, Any],
        idempotency_key: Optional[str] = None,
        *,
        retries: int = SUBMIT_RETRIES,
    ) -> dict[str, Any]:
        """Submit a signed position command.

        Transient rejections (e.g. ``price_stale`` while the API's price feed
        reconnects) are resent up to ``retries`` times, waiting as the API asks.
        Timeouts and dropped connections are resent too. Every attempt carries
        the same ``Idempotency-Key``: if the API recorded a command whose reply
        was lost, the resend returns that command instead of placing a second.
        Raises ``TensoraderAPIError`` (an ``HTTPError``) if the API still rejects it.
        """
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        key = idempotency_key or new_uuid()
        attempt = 0
        while True:
            stream = self.stream
            if stream is not None and stream.connected:
                try:
                    status, data = stream.command(
                        self._headers("POST", PATH_POSITIONS, body, key), body
                    )
                except (TimeoutError, ConnectionError) as exc:
                    # Same Idempotency-Key on the resend (WebSocket or REST), so a
                    # command the API already recorded is returned, not doubled.
                    if attempt >= retries:
                        raise requests.ConnectionError(f"miner stream: {exc}") from exc
                    attempt += 1
                    logger.info(
                        "Stream command got no reply (%s); resending (attempt %d/%d)",
                        exc, attempt, retries,
                    )
                    time.sleep(1.0)
                    continue
                if status < 400:
                    return data
                err = TensoraderAPIError.from_payload(status, data)
                if err.code == "expired_request" and attempt < retries:
                    self.sync_clock()
                    attempt += 1
                    continue
                if not err.retryable or attempt >= retries:
                    raise err
                attempt += 1
                wait = min(max(err.retry_after or 1.0, 0.5), MAX_RETRY_WAIT_SECONDS)
                logger.info(
                    "API busy (%s); resending in %.0fs (attempt %d/%d)",
                    err.code, wait, attempt, retries,
                )
                time.sleep(wait)
                continue
            try:
                r = self._request(
                    "POST",
                    PATH_POSITIONS,
                    body=body,
                    signed=True,
                    idempotency_key=key,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt >= retries:
                    raise
                attempt += 1
                logger.info(
                    "API did not answer (%s); resending same command (attempt %d/%d)",
                    type(exc).__name__,
                    attempt,
                    retries,
                )
                time.sleep(1.0)
                continue
            if r.status_code < 400:
                return r.json()
            err = TensoraderAPIError.from_response(r)
            if not err.retryable or attempt >= retries:
                raise err
            attempt += 1
            wait = min(max(err.retry_after or 1.0, 0.5), MAX_RETRY_WAIT_SECONDS)
            logger.info(
                "API busy (%s); resending in %.0fs (attempt %d/%d)",
                err.code,
                wait,
                attempt,
                retries,
            )
            time.sleep(wait)

    def cancel_order(
        self,
        order_id: str,
        *,
        pair: str,
        client_order_id: str,
        idempotency_key: Optional[str] = None,
    ) -> dict[str, Any]:
        """Withdraw an unfilled order. ``order_id`` is the id returned by submit."""
        return self.submit_position(
            {
                "client_order_id": client_order_id,
                "action": "cancel",
                "pair": pair,
                "order_type": "limit",
                "order_id": order_id,
                "created_at": utc_now(),
            },
            idempotency_key=idempotency_key,
        )

    def list_orders(self, *, status: Optional[list[str]] = None) -> dict[str, Any]:
        """Signed list of the caller's resting, cancelled, and open orders.

        Closed and liquidated trades are not included. Each item has
        ``order_id``; filled items also have ``position_id``. Filter with
        ``status`` (e.g. ``["ordered", "opened"]``).
        """
        path = PATH_POSITIONS
        if status:
            path = f"{path}?{urlencode([('status', s) for s in status])}"
        r = self._request("GET", path, signed=True, idempotent=False)
        r.raise_for_status()
        return r.json()

    def get_order(self, order_id: str) -> dict[str, Any]:
        """Signed read of the caller's own order. ``order_id`` comes from submit.

        Once the order has filled, the body includes ``position_id``.
        """
        r = self._request("GET", _path_order(order_id), signed=True, idempotent=False)
        r.raise_for_status()
        return r.json()

    def get_position(self, position_id: str) -> dict[str, Any]:
        """Signed read of a filled position. ``position_id`` comes from the filled order."""
        return self.get_order(position_id)

    def get_order_events(self, order_id: str, *, after_sequence: int = 0) -> dict[str, Any]:
        path = _path_order_events(order_id)
        if after_sequence:
            path = f"{path}?after_sequence={int(after_sequence)}"
        r = self._request("GET", path, signed=True, idempotent=False)
        r.raise_for_status()
        return r.json()

    def closed_positions(
        self,
        miner_id: str,
        *,
        limit: Optional[int] = None,
        before: Optional[str] = None,
    ) -> dict[str, Any]:
        """Signed closed and liquidated trades for this miner's own ``miner_id``.

        Newest first. Follow ``next_before`` while ``has_more`` is true.
        Another miner's id is refused.
        """
        path = f"{PATH_MINERS}/{miner_id}/closed-positions"
        query = []
        if limit is not None:
            query.append(("limit", str(int(limit))))
        if before:
            query.append(("before", before))
        if query:
            path = f"{path}?{urlencode(query)}"
        r = self._request("GET", path, signed=True, idempotent=False)
        r.raise_for_status()
        return r.json()

    def list_miners(self) -> list[dict[str, Any]]:
        """Miner performance rows, signed so a validator also gets
        ``strategy_opens``. Validators score these fields locally."""
        r = self._request("GET", PATH_MINERS, signed=True, idempotent=False)
        r.raise_for_status()
        return r.json()

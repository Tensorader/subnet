from __future__ import annotations

import hashlib
import json
import logging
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
PATH_SCORES_LATEST = "/scores/latest"
PATH_MINERS = "/miners"
PATH_EQUITY_HISTORIES = "/miners/equity-histories"
PATH_HEALTHZ = "/healthz"


def _path_miner_by_hotkey(hotkey: str) -> str:
    return f"{PATH_MINERS}/by-hotkey/{hotkey}"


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

    Miner rows are created by the API from the subnet metagraph — there is no
    client-side /miners/register call. A miner tracks an order only by the
    ``order_id`` returned when the API accepts it.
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
        self, payload: dict[str, Any], idempotency_key: Optional[str] = None
    ) -> dict[str, Any]:
        body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        r = self._request(
            "POST",
            PATH_POSITIONS,
            body=body,
            signed=True,
            idempotency_key=idempotency_key,
        )
        if r.status_code >= 400:
            # Avoid logging full server bodies (may echo request details).
            detail = (r.text or "")[:200].replace("\n", " ")
            logger.error("submit_position failed: status=%s detail=%s", r.status_code, detail)
        r.raise_for_status()
        return r.json()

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
        """Signed list of the caller's own orders and positions.

        Each item has ``order_id``; filled items also have ``position_id``.
        Filter with ``status`` (e.g. ``["ordered", "opened"]``).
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

    def get_miner_by_hotkey(self, hotkey: Optional[str] = None) -> dict[str, Any]:
        r = self._request("GET", _path_miner_by_hotkey(hotkey or self.hotkey))
        r.raise_for_status()
        return r.json()

    def latest_score_snapshot(self) -> dict[str, Any]:
        r = self._request("GET", PATH_SCORES_LATEST)
        r.raise_for_status()
        return r.json()

    def list_equity_histories(self) -> dict[str, Any]:
        r = self._request("GET", PATH_EQUITY_HISTORIES)
        r.raise_for_status()
        return r.json()

    def list_miners(self) -> list[dict[str, Any]]:
        """Public performance rows. Validators score these fields locally."""
        r = self._request("GET", PATH_MINERS)
        r.raise_for_status()
        return r.json()

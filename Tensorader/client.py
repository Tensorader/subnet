from __future__ import annotations

import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Any, Callable, Optional
from urllib.parse import urlparse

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


def _path_position(position_id: str) -> str:
    return f"{PATH_POSITIONS}/{position_id}"


def _path_position_events(position_id: str) -> str:
    return f"{PATH_POSITIONS}/{position_id}/events"


def _path_miner_by_hotkey(hotkey: str) -> str:
    return f"{PATH_MINERS}/by-hotkey/{hotkey}"


def _path_miner_positions(miner_id: str) -> str:
    return f"{PATH_MINERS}/{miner_id}/positions"


def new_uuid() -> str:
    return str(uuid.uuid4())


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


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
    client-side /miners/register call.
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

    def _headers(self, method: str, path: str, body: bytes, idempotency_key: str) -> dict[str, str]:
        timestamp = utc_now()
        nonce = new_uuid()
        message = build_signed_message(
            contract_version=self.contract_version,
            method=method,
            path=self._sign_path(path),
            timestamp=timestamp,
            nonce=nonce,
            idempotency_key=idempotency_key,
            body=body,
        )
        signature = self.sign_fn(message)
        return {
            "X-Tensorader-Hotkey": self.hotkey,
            "X-Tensorader-Timestamp": timestamp,
            "X-Tensorader-Nonce": nonce,
            "Idempotency-Key": idempotency_key,
            "X-Tensorader-Contract": self.contract_version,
            "X-Tensorader-Signature": signature,
            "Content-Type": "application/json",
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        body: bytes = b"",
        signed: bool = False,
        idempotency_key: Optional[str] = None,
    ) -> requests.Response:
        url = self._url(path)
        headers = {"Accept": "application/json"}
        if signed:
            headers.update(
                self._headers(method, path, body, idempotency_key or new_uuid())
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

    def get_position(self, position_id: str) -> dict[str, Any]:
        r = self._request("GET", _path_position(position_id))
        r.raise_for_status()
        return r.json()

    def get_position_events(
        self, position_id: str, *, after_sequence: int = 0
    ) -> dict[str, Any]:
        path = _path_position_events(position_id)
        if after_sequence:
            path = f"{path}?after_sequence={int(after_sequence)}"
        r = self._request("GET", path)
        r.raise_for_status()
        return r.json()

    def get_miner_by_hotkey(self, hotkey: Optional[str] = None) -> dict[str, Any]:
        r = self._request("GET", _path_miner_by_hotkey(hotkey or self.hotkey))
        r.raise_for_status()
        return r.json()

    def list_miner_positions(self, miner_id: str) -> dict[str, Any]:
        r = self._request("GET", _path_miner_positions(miner_id))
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
        r = self._request("GET", PATH_MINERS)
        r.raise_for_status()
        return r.json()

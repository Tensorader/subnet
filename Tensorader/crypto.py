"""SR25519 helpers for score-snapshot publisher verification."""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def verify_sr25519(hotkey: str, message: str, signature_hex: str) -> bool:
    """Verify a Bittensor SR25519 signature over a UTF-8 message string."""
    try:
        from bittensor_wallet import Keypair
    except ImportError as exc:  # pragma: no cover
        logger.error("bittensor_wallet is required for signature verification")
        raise RuntimeError("bittensor_wallet not installed") from exc

    try:
        signature = bytes.fromhex(signature_hex.lower().removeprefix("0x"))
    except ValueError:
        return False

    try:
        kp = Keypair(ss58_address=hotkey)
        return bool(kp.verify(message, signature))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Signature verification failed for %s: %s", hotkey, exc)
        return False

"""Subnet configuration defaults (override via CLI / env)."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# Load subnet/.env so API_BASE_URL (and other keys) are available via os.environ.
_SUBNET_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_SUBNET_ROOT / ".env")

CONTRACT_VERSION = "0.1.0"
SCORING_VERSION = "tas-score/1.0.0"
_FALLBACK_API_BASE = "https://tensorader.com/api/v1"
API_BASE_URL = (
    os.environ.get("API_BASE_URL")
    or os.environ.get("TENSORADER_API_BASE")
    or _FALLBACK_API_BASE
)
DEFAULT_API_BASE = API_BASE_URL
DEFAULT_NETUID = 0
REQUEST_SKEW_SECONDS = 30
SNAPSHOT_MAX_AGE_SECONDS = 300
MINER_LOOP_SECONDS = 5
VALIDATOR_LOOP_SECONDS = 60
SAFE_NO_WEIGHT_POLICY = "skip"  # skip set_weights; keep last on-chain weights

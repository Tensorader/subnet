"""Subnet configuration defaults (override via CLI / env)."""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

# Load subnet/.env so API_BASE_URL (and other keys) are available via os.environ.
_SUBNET_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(_SUBNET_ROOT / ".env")

CONTRACT_VERSION = "0.1.0"
SCORING_VERSION = "tas-score/1.8.0"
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
# How often the running validator fast-forwards to origin/main and restarts
# onto the updated neurons/validator.py (reference: once per 3600 seconds).
VALIDATOR_UPDATE_SECONDS = 3600
# Every open order must carry a stop-loss. Its distance from limit_price, as a
# fraction of limit_price, must be within [MIN, MAX]; the API rejects anything
# else. Intents without a stop_loss get the default.
STOP_LOSS_DEFAULT_PCT = 0.05
STOP_LOSS_MIN_PCT = 0.02
STOP_LOSS_MAX_PCT = 0.10
# Max drawdown (all-time peak-to-trough equity, percent) above which a miner is
# eliminated: raw score 0 and weight 0. Same rule as the API.
MAX_DRAWDOWN_ELIMINATION_PERCENT = 10.0
# Only the top N eligible miners by raw score get weight; every other UID gets 0.
WEIGHTED_TOP_MINERS = 21
SAFE_NO_WEIGHT_POLICY = "skip"  # skip set_weights; keep last on-chain weights
# While the API reports mining_stop (admin reset, before start), validators put
# weight 1 on every UID of this coldkey, including those with a validator
# permit, and 0 on every other UID. While mining is running, this coldkey is
# scored with the others and then given weight 0 (it does not take a top-N slot).
MINING_STOP_COLDKEY = "5GLUhCyZALfdUjmZQJuLFKcRqsikNRCRncTMZvoxB6oHNWVU"

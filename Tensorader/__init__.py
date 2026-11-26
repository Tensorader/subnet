"""Tensorader subnet package — miner/validator adapters for the simulation API."""

__version__ = "0.1.0"
__spec_version__ = 1000  # 0.1.0 -> 1000*0 + 10*1 + 0

from Tensorader import client, scoring_consumer, strategy

__all__ = [
    "__version__",
    "__spec_version__",
    "client",
    "scoring_consumer",
    "strategy",
    "chain",
    "cli",
]

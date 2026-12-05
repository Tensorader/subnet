"""Pluggable miner strategies.

Each concrete strategy lives in its own module under this package
(e.g. ``idle.py``, ``demo_limit.py``). Load by class name via ``load_strategy``.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil

from Tensorader.strategy.base import (
    PositionIntent,
    Strategy,
    check_stop_loss,
    stop_loss_price,
    utc_now,
)
from Tensorader.strategy.demo_limit import DemoLimitStrategy
from Tensorader.strategy.idle import IdleStrategy
from Tensorader.strategy.prices import fetch_binance_price, fetch_price, server_price

__all__ = [
    "DemoLimitStrategy",
    "IdleStrategy",
    "PositionIntent",
    "Strategy",
    "check_stop_loss",
    "stop_loss_price",
    "fetch_binance_price",
    "fetch_price",
    "server_price",
    "list_strategy_classes",
    "load_strategy",
    "utc_now",
]


def list_strategy_classes() -> dict[str, type]:
    """Return concrete strategy classes in this package, keyed by class name."""
    package = importlib.import_module(__name__)
    found: dict[str, type] = {}

    for module_info in pkgutil.iter_modules(package.__path__, package.__name__ + "."):
        module = importlib.import_module(module_info.name)
        for name, obj in vars(module).items():
            if not inspect.isclass(obj):
                continue
            if obj is Strategy or not name.endswith("Strategy"):
                continue
            if getattr(obj, "__module__", None) != module.__name__:
                continue
            if not callable(getattr(obj, "next_intents", None)):
                continue
            found[name] = obj
    return found


def load_strategy(name: str) -> Strategy:
    """
    Instantiate a strategy by class name (e.g. ``IdleStrategy``, ``DemoLimitStrategy``).

    Also accepts the strategy's short ``name`` attribute for convenience.
    """
    classes = list_strategy_classes()
    if name in classes:
        return classes[name]()

    for cls in classes.values():
        if getattr(cls, "name", None) == name:
            return cls()

    available = ", ".join(sorted(classes))
    raise ValueError(f"Unknown strategy {name!r}. Available strategy classes: {available}")

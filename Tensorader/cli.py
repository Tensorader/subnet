"""CLI config for Tensorader neurons on Bittensor 11 (no bt.Config)."""

from __future__ import annotations

import argparse
import os
from types import SimpleNamespace
from typing import Optional, Sequence
from urllib.parse import urlparse

from Tensorader.const import API_BASE_URL


def _ns(**kwargs) -> SimpleNamespace:
    return SimpleNamespace(**kwargs)


def _env_flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def validate_api_base(api_base: str) -> str:
    """Require HTTPS unless loopback or TENSORADER_ALLOW_INSECURE_HTTP is set."""
    parsed = urlparse(api_base)
    if parsed.scheme == "https":
        return api_base
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"}:
        return api_base
    if _env_flag("TENSORADER_ALLOW_INSECURE_HTTP"):
        return api_base
    raise SystemExit(
        f"Refusing non-HTTPS API base {api_base!r}. "
        "Use https://…, a localhost URL, or set TENSORADER_ALLOW_INSECURE_HTTP=1."
    )


def build_parser(role: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=f"Tensorader {role}")
    parser.add_argument("--netuid", type=int, required=True, help="Subnet netuid")
    parser.add_argument("--wallet.name", dest="wallet_name", type=str, default="default")
    parser.add_argument("--wallet.hotkey", dest="wallet_hotkey", type=str, default="default")
    parser.add_argument(
        "--wallet.path",
        dest="wallet_path",
        type=str,
        default=os.path.expanduser("~/.bittensor/wallets"),
    )
    parser.add_argument(
        "--subtensor.network",
        dest="network",
        type=str,
        default="finney",
        help="Network name (finney/test/local) or ws(s) endpoint URL",
    )
    parser.add_argument(
        "--subtensor.chain_endpoint",
        dest="chain_endpoint",
        type=str,
        default=None,
        help="Optional explicit chain endpoint (overrides network URL map)",
    )
    parser.add_argument(
        "--neuron.name",
        dest="neuron_name",
        type=str,
        default=role,
        help="Local state directory name under the logging root",
    )
    parser.add_argument(
        "--neuron.api_base",
        dest="api_base",
        type=str,
        default=API_BASE_URL,
        help="Tensorader API base URL (versioned root, e.g. .../api/v1)",
    )
    parser.add_argument(
        "--neuron.disable_set_weights",
        dest="disable_set_weights",
        action="store_true",
        default=False,
        help="Validator only: skip on-chain set_weights",
    )
    parser.add_argument(
        "--logging.info",
        dest="log_info",
        action="store_true",
        default=True,
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--logging.debug",
        dest="log_debug",
        action="store_true",
        default=False,
    )
    if role == "miner":
        from Tensorader.strategy import list_strategy_classes

        available = ", ".join(sorted(list_strategy_classes()))
        parser.add_argument(
            "--strategy",
            type=str,
            default=None,
            help=(
                "Strategy class name defined in Tensorader.strategy "
                f"({available}). Falls back to TENSORADER_STRATEGY, then IdleStrategy."
            ),
        )
    return parser


def resolve_strategy_name(cli_value: Optional[str] = None) -> str:
    """CLI ``--strategy`` > ``TENSORADER_STRATEGY`` > ``IdleStrategy``."""
    return (
        (cli_value or "").strip()
        or (os.environ.get("TENSORADER_STRATEGY") or "").strip()
        or "IdleStrategy"
    )


def parse_config(role: str, argv: Optional[Sequence[str]] = None) -> SimpleNamespace:
    parser = build_parser(role)
    args = parser.parse_args(list(argv) if argv is not None else None)
    network = args.chain_endpoint or args.network
    full_path = os.path.expanduser(
        f"~/.bittensor/miners/{args.wallet_name}/{args.wallet_hotkey}/netuid{args.netuid}/{args.neuron_name}"
    )
    os.makedirs(full_path, exist_ok=True)
    strategy = None
    if role == "miner":
        strategy = resolve_strategy_name(getattr(args, "strategy", None))
    api_base = validate_api_base(args.api_base or API_BASE_URL)
    return _ns(
        role=role,
        netuid=args.netuid,
        wallet_name=args.wallet_name,
        wallet_hotkey=args.wallet_hotkey,
        wallet_path=args.wallet_path,
        network=network,
        neuron_name=args.neuron_name,
        api_base=api_base,
        disable_set_weights=bool(args.disable_set_weights),
        log_debug=bool(args.log_debug),
        strategy=strategy,
        full_path=full_path,
    )

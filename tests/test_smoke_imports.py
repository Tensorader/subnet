from __future__ import annotations


def test_package_version_and_modules():
    import Tensorader

    assert Tensorader.__version__ == "0.1.0"
    assert Tensorader.__spec_version__ == 1000

    from Tensorader import client, scoring_consumer, strategy
    from Tensorader.const import CONTRACT_VERSION
    from Tensorader.protocol import HealthChallenge
    from Tensorader.chain import ChainNeuron, MetagraphView
    from Tensorader.cli import build_parser

    assert CONTRACT_VERSION == "0.1.0"
    assert client.TensoraderAPIClient is not None
    assert hasattr(scoring_consumer, "validate_snapshot")
    assert strategy.load_strategy("idle").name == "idle"
    assert HealthChallenge.__name__ == "HealthChallenge"
    assert HealthChallenge().deserialize()["challenge_id"] == ""
    assert ChainNeuron is not None
    assert MetagraphView is not None
    assert build_parser("miner") is not None


def test_setup_reads_version():
    import re
    from pathlib import Path

    init = Path(__file__).resolve().parents[1] / "Tensorader" / "__init__.py"
    text = init.read_text()
    match = re.search(r"^__version__ = ['\"]([^'\"]*)['\"]", text, re.M)
    assert match and match.group(1) == "0.1.0"


def test_unsafe_update_disabled():
    from Tensorader.etc import update

    assert update() is None

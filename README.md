<div align="center">

<img src="Tensorader/assets/logo.png" alt="Tensorader" width="160" height="160" />

# Tensorader - Decentralized AI Trading Intelligence 
[Tensorader](https://tensorader.com)
</div>

---
- [Intro](#Intro)
- [Installation](#installation)
- [Mining](#Mining)
- [Scoring](#Scoring)
- [Disclaimer](#Disclaimer)
- [License](#license)

## Intro

Tensorader is a Bittensor subnet for simulated algorithmic trading. Miners submit signed position intents to a shared simulation API; the API marks positions to live market feeds, tracks equity, and publishes score snapshots. Validators consume those snapshots and set on-chain weights.

Positions travel over **signed HTTPS** to the Tensorader API. Neurons target **Bittensor 11** (`SyncClient` + `SetWeights`); the old Axon/Dendrite/Synapse stack is not used.

The simulation contract is versioned (`0.1.0` / scoring `tas-score/1.0.0`). Public API base:

```text
https://tensorader.com/api/v1
```

Please reference the monorepo overview and API contracts in the parent [Tensorader](https://github.com/tensorader/subnet) repository for domain semantics.

## Installation

For first-time miners, please follow the [Bittensor mining guide](https://www.bittensor.com/docs/guides/mining) to create a wallet and register a hotkey.

Please avoid using the root account, and make sure Python 3.10+ is available as command `python` under a regular user account. Ubuntu 22.04 is recommended; other OSes can work with minimum tweaks.

#### Setup

```bash
sudo apt update
sudo apt install npm -y
sudo npm install pm2 -g

git clone https://github.com/Tensorader/subnet
cd subnet

make install
# or: python -m venv .venv && . .venv/bin/activate && pip install -e .
```

#### Tests

```bash
make test
```

#### Miner

```bash
# optional
. .venv/bin/activate
#
export PYTHONPATH=neurons:.

pm2 start neurons/miner.py \
    --name tensorader-miner -- \
    --netuid 7 \
    --wallet.name {coldkey} \
    --wallet.hotkey {hotkey} \
    --strategy DemoLimitStrategy
    # --subtensor.network test
```

#### Validator

```bash
# optional
. .venv/bin/activate
#
export PYTHONPATH=neurons:.

pm2 start neurons/validator.py \
    --name tensorader-validator -- \
    --netuid 7 \
    --wallet.name {coldkey} \
    --wallet.hotkey {hotkey}
    # --subtensor.network test
```

#### Configure

| Env / flag | Meaning |
|---|---|
| `API_BASE_URL` (in `subnet/.env`) / `--neuron.api_base` | API base URL (default `https://tensorader.com/api/v1`; non-loopback HTTP requires `TENSORADER_ALLOW_INSECURE_HTTP=1`) |
| `TENSORADER_STRATEGY` / `--strategy` | Strategy class from `Tensorader.strategy` (default `IdleStrategy`) |

## Mining

After on-chain registration, the API discovers miners automatically by syncing the subnet metagraph (hotkey, coldkey, uid). Miners do **not** call `/miners/register`. They periodically run a pluggable strategy that emits zero or more position intents (open / close) over SR25519-signed HTTPS; fill and PnL are computed inside the simulation API against market feeds (e.g. Binance).

Strategies live under `Tensorader/strategy/`, one module per class. Select a strategy by class name:

```bash
python neurons/miner.py \
    --netuid 7 \
    --wallet.name {coldkey} \
    --wallet.hotkey {hotkey} \
    --strategy <STRATEGY>
```

| Class | Module | Behavior |
|---|---|---|
| `IdleStrategy` | `strategy/idle.py` | Safe default — never opens positions |
| `DemoLimitStrategy` | `strategy/demo_limit.py` | BTC long at Binance mid, 2x leverage, TP +5%, SL −2% |

Add a new strategy by creating `Tensorader/strategy/<name>.py` with a `*Strategy` class that implements `next_intents(context)`. It is discovered automatically; pass the class name to `--strategy`. An unknown name logs an error and exits.

One machine can run multiple miners with different hotkeys (separate processes / wallets).

#### Testnet

Testnet can be used for connection testing (`--subtensor.network test`). Point `API_BASE_URL` in `subnet/.env` at a reachable simulation API. Strategy quality is evaluated from API score snapshots, not from Synapse responses.

## Scoring

There is no single “best” trading style. The API stores miner actions, status, and 1m equity OHLC histories. Validators fetch `/miners/equity-histories` (OHLC bars plus pnl%, max risk / drawdown, registration time, and related account fields), score locally (`scoring_version = tas-score/1.0.0`), bind by `miner_uid` (fallback: hotkey), then set on-chain weights. The API syncs resulting metagraph incentives back into Mongo as each miner’s `weight`. If scoring finds **zero eligible miners**, validators **skip** `set_weights` (safe no-weight policy).

At a high level, each miner receives a non-negative raw score from a 30-day window of equity closes, then weights are allocated across the metagraph.

A simple number **raw** is used to evaluate miners, where:

```text
pnl₃₀ = (Bₙ − B₀) / B₀

dd₃₀  = max over t of  (Pₜ − Bₜ) / Pₜ

pf₃₀  = Σ max(rᵢ, 0)  /  Σ |min(rᵢ, 0)|

wr₃₀  = (days in profit) / (total days)

mar   = max(pnl₃₀, 0) / max(dd₃₀, ε)

φ_mar = M_mar · mar / (mar + K_mar)

g_pf  = 1 / (1 + e^(−log(pf₃₀)))

φ_wr  = wr₃₀ · g_pf

φ_cons =
    C_max · c / (c + K_c)     if c ≥ 0
    −C_pen · c²               if c < 0

φ_trend = T_max · tanh(trend₃₀ / T_scale)

ρ₃₀   = e^(−α · dd₃₀^p)

score₃₀ = ρ₃₀ · (φ_mar + φ_wr + φ_cons + φ_trend)

raw   = max(m_ema · score₃₀, 0)
```

Here **Bₜ** is equity, **Pₜ** is the running peak, **rᵢ** are daily returns, **c** is the consistency EMA return, **trend₃₀** is the OLS equity slope normalized by **B₀**, and **m_ema** is a long-horizon EMA multiplier.

Constants match live code:

```text
M_mar = 3,   K_mar = 2,   C_max = 1,   K_c = 0.5,
C_pen = 2,   T_max = 0.5, T_scale = 0.05,   α = 4,   p = 2
```

Miners are eliminated (`raw = 0`) on ruin, excessive daily risk, or prolonged inactivity. Eligible raw scores are then mapped to weights:

```text
N_top = max(1, ceil(0.20 · N))

        0.80 · sᵢ / Σ_{j in Top} sⱼ      if i in Top
wᵢ  =
        0.20 · sᵢ / Σ_{j not in Top} sⱼ  if i not in Top
```

Weights are quantized to `u16` for chain submission.

Normative scoring details live with the API domain layer (`tensorader_api.domain.scoring`). The subnet package only validates snapshots and emits weights (`Tensorader/scoring_consumer.py`).

#### Performance

Miners are encouraged to build strategies that compound edge under drawdown constraints, not one-shot speculative opens. Start from `DemoLimitStrategy`, then replace it with your own module under `Tensorader/strategy/`. Use the public dashboard and score snapshots to compare equity paths across miners.

## Disclaimer

Past performance is no guarantee of future results. The subnet does not provide financial advice. Trading and simulation-based strategies carry inherent risks, including the risk of partial or total loss of capital. The subnet is not responsible for profits or losses resulting from strategies shared by the Bittensor community.

## License

This repository is licensed under the MIT License.

```text
# The MIT License (MIT)
# Copyright © 2023 Yuma Rao
# Copyright © 2026 Tensorader

# Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
# documentation files (the “Software”), to deal in the Software without restriction, including without limitation
# the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software,
# and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

# The above copyright notice and this permission notice shall be included in all copies or substantial portions of
# the Software.

# THE SOFTWARE IS PROVIDED “AS IS”, WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO
# THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL
# THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
# OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
# DEALINGS IN THE SOFTWARE.
```

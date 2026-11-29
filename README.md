<div align="center">

<img src="Tensorader/assets/logo.png" alt="Tensorader" width="160" height="160" />

# Tensorader - Decentralized AI Trading Intelligence 
[Website](https://tensorader.com)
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


| Env / flag                                              | Meaning                                                                                                               |
| ------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `API_BASE_URL` (in `subnet/.env`) / `--neuron.api_base` | API base URL (default `https://tensorader.com/api/v1`; non-loopback HTTP requires `TENSORADER_ALLOW_INSECURE_HTTP=1`) |
| `TENSORADER_STRATEGY` / `--strategy`                    | Strategy class from `Tensorader.strategy` (default `IdleStrategy`)                                                    |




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


| Class               | Module                   | Behavior                                             |
| ------------------- | ------------------------ | ---------------------------------------------------- |
| `IdleStrategy`      | `strategy/idle.py`       | Safe default — never opens positions                 |
| `DemoLimitStrategy` | `strategy/demo_limit.py` | BTC long at Binance mid, 2x leverage, TP +5%, SL −2% |


Add a new strategy by creating `Tensorader/strategy/<name>.py` with a `*Strategy` class that implements `next_intents(context)`. It is discovered automatically; pass the class name to `--strategy`. An unknown name logs an error and exits.

One machine can run multiple miners with different hotkeys (separate processes / wallets).

#### Testnet

Testnet can be used for connection testing (`--subtensor.network test`). Point `API_BASE_URL` in `subnet/.env` at a reachable simulation API. Strategy quality is evaluated from API score snapshots, not from Synapse responses.

## Scoring

There is no single “best” trading style. The API stores miner actions, status, and 1m equity OHLC histories. Validators fetch `/miners/equity-histories` (OHLC bars plus pnl%, max risk / drawdown, registration time, and related account fields), score locally (`scoring_version = tas-score/1.0.0`), bind by `miner_uid` (fallback: hotkey), then set on-chain weights. The API syncs resulting metagraph incentives back into Mongo as each miner’s `weight`. If scoring finds **zero eligible miners**, validators **skip** `set_weights` (safe no-weight policy).

Each miner receives a non-negative **raw** score from the retained 1m equity closes (the API keeps at most 30 days). **Bₜ** is the close of bar t, **B₀** the oldest close in that series, and **Bₙ** the latest. If the history is empty, the series is `[I, E]`, where **I** is initial funds (default 10 000) and **E** is current equity.

Daily inputs collapse those closes to UTC days. **Dᵢ** is the last close of each UTC day, and

```math
rᵢ = (Dᵢ − Dᵢ₋₁) / Dᵢ₋₁     (0 when Dᵢ₋₁ = 0)
```

With fewer than two distinct days, the return list is empty.

```math
pnl₃₀ = (Bₙ − B₀) / B₀          (0 when B₀ = 0)

dd₃₀  = max over t of (Pₜ − Bₜ) / Pₜ
Pₜ = max of closes up to t; a non-positive peak is skipped

G⁺ = Σ max(rᵢ, 0),    G⁻ = Σ |min(rᵢ, 0)|

pf₃₀ = G⁺ / G⁻                  when G⁻ > 0
       10                       when G⁻ = 0 and G⁺ > 0
       0                        otherwise

wr₃₀ = |{ rᵢ > 0 }| / |{ rᵢ }|  (0 when there are no daily returns)

c₀ = B₀
cₜ = 0.3 · Bₜ + 0.7 · cₜ₋₁      for t = 1 … n
cons = (cₙ − B₀) / B₀           (0 when B₀ = 0)

trend₃₀ = 0                     when fewer than 2 closes, or B₀ = 0
          β / B₀                otherwise
β = Σ (x − x̄)(B − B̄) / max( Σ (x − x̄)² , ε )
x = 0, 1, …, n                  (n is the index of Bₙ)

mar   = max(pnl₃₀, 0) / max(dd₃₀, ε)

φ_mar = M_mar · mar / (mar + K_mar)

p     = max(pf₃₀, ε)
g_pf  = 1 / (1 + e^(−ln p))  =  p / (p + 1)

φ_wr  = wr₃₀ · g_pf

φ_cons = C_max · cons / (cons + K_c)    when cons ≥ 0
         −C_pen · cons²                 when cons < 0

φ_trend = T_max · tanh(trend₃₀ / T_scale)

ρ₃₀   = e^( −α · max(dd₃₀, 0)^p )

score₃₀ = ρ₃₀ · (φ_mar + φ_wr + φ_cons + φ_trend)
```

**cons** is the return of an EMA (α = 0.3) of the closes against **B₀**. **trend₃₀** is the OLS slope of closes against the bar index, divided by **B₀**. **g_pf** is the logistic of ln(p), which simplifies to p / (p + 1). MAR and ρ use the close-path **dd₃₀**. The stored `max_drawdown_30` is the maximum of that close-path value, the intrabar drawdown (running peak of bar highs versus bar lows), and the API `max_risk_percent` and `drawdown_percent` divided by 100.

A span-90 EMA of the same closes, seeded at initial funds, scales the score. The update runs once per close, including **B₀**:

```math
α_ema = 2 / 91
M₀ = I
M ← α_ema · Bₜ + (1 − α_ema) · M

R = (M − I) / I                     (0 when I = 0)

m_ema = 0.95                        when 1 + R ≤ 10⁻⁶
        1 + λ · clamp( ln(1+R) / ln(1 + R_ref) , −1, 1 )
                                    otherwise

raw = 0                             when eliminated
      max(m_ema · score₃₀, 0)       otherwise
```

Constants in live code (`tas-score/1.0.0`):

```math
ε = 10⁻⁹
M_mar = 3,    K_mar = 2
C_max = 1,    K_c = 0.5,    C_pen = 2
T_max = 0.5,  T_scale = 0.05
α = 4,        p = 2
λ = 0.05,     R_ref = 1
```

Elimination sets **raw = 0**. A miner is eliminated when any of these holds:

- **ruin** — current equity ≤ 0, or account return ≤ −1. Account return is `pnl_percent / 100` when the API sends it, and **E / I − 1** otherwise.
- **daily risk** — `daily_risk_percent / 100` > 0.25 (today’s peak-to-current equity drawdown). A value of exactly 0.25 stays eligible.
- **inactivity** — more than 12 hours since the last accepted command, or since registration when no command has been accepted. A gap of exactly 12 hours stays eligible.

Eligible miners are those with **raw > 0**, ordered by raw score descending and hotkey ascending. **N** is that count, and **sᵢ** are those raw scores. Everyone else has weight 0 and is left out of **N**.

```math
N = 0  →  no weights; set_weights is skipped
N = 1  →  w = 1

K = max(1, ceil(0.20 · N))
Top = the first K eligible miners

wᵢ = 0.80 · sᵢ / Σ_{j in Top} sⱼ         when i ∈ Top
     0.20 · sᵢ / Σ_{j ∉ Top} sⱼ          when i ∉ Top
```


When the non-top set is empty, the top weights are divided by their sum so they add to 1. After binding to metagraph UIDs (`miner_uid` when that slot still holds the miner hotkey, otherwise the hotkey’s index), the bound weights are divided by their sum again. Chain submission quantizes them to `u16`.

These formulas are what `Tensorader/scoring.py` computes from `/miners/equity-histories`.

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

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the “Software”), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED “AS IS”, WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
```


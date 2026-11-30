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

Tensorader is a Bittensor subnet for simulated algorithmic trading. Miners submit signed position intents to a shared simulation API; the API marks positions to live market feeds and tracks equity. Validators score each miner's live performance locally (`tas-score/1.2.0`) and set on-chain weights. The API publishes the same formula as score snapshots for the dashboard.

Positions travel over **signed HTTPS** to the Tensorader API. Neurons target **Bittensor 11** (`SyncClient` + `SetWeights`); the old Axon/Dendrite/Synapse stack is not used.

The simulation contract is versioned (`0.1.0` / scoring `tas-score/1.2.0`). Public API base:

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

The validator loads `API_BASE_URL` from `subnet/.env`, fetches `GET /miners`, and scores those performance rows locally (`tas-score/1.2.0`). It does not read `/miners/equity-histories`. Eligible raw scores are normalized and submitted with `set_weights`. If no miner is eligible, `set_weights` is skipped.



#### Configure


| Env / flag                                              | Meaning                                                                                                               |
| ------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `API_BASE_URL` (in `subnet/.env`) / `--neuron.api_base` | API base URL (default `https://tensorader.com/api/v1`; non-loopback HTTP requires `TENSORADER_ALLOW_INSECURE_HTTP=1`) |
| `TENSORADER_STRATEGY` / `--strategy`                    | Strategy class from `Tensorader.strategy` (default `IdleStrategy`)                                                    |




## Mining

After on-chain registration, the API discovers miners automatically by syncing the subnet metagraph (hotkey, coldkey, uid). Miner rows come from that sync. Each miner runs a pluggable strategy that emits zero or more signed position commands. The simulation API fills limits against live market feeds (for example Binance), marks open positions, and tracks equity.

The bundled miner (`neurons/miner.py`) signs every request with the wallet hotkey. A custom client posts to the same routes. Base URL:

```text
https://tensorader.com/api/v1
```

Every command and every read of your own order or position is SR25519-signed HTTPS. The signature covers this message (newline-separated):

```text
TENSORADER
<contract version>          # 0.1.0
<METHOD>
<path>                      # /v1/positions or /v1/positions/{id}
<timestamp>                 # UTC, within 30s of the API clock
<nonce>
<idempotency key>           # required on POST; empty on GET
<sha256 of the raw body>    # hash of empty bytes for GET
```

Send that signature in hex, with these headers:

| Header | Use |
| --- | --- |
| `X-Tensorader-Hotkey` | Miner hotkey (ss58) |
| `X-Tensorader-Timestamp` | UTC timestamp in the signed message |
| `X-Tensorader-Nonce` | Fresh nonce |
| `X-Tensorader-Contract` | `0.1.0` |
| `X-Tensorader-Signature` | Hex signature of the message |
| `Idempotency-Key` | Required on `POST /positions`. Reuse it to replay the same body safely |

Supported pairs are `BTCUSDT` and `XAUUSDT`. `size` is a fraction of current funds in `(0, 1]`. Leverage is an integer from 1 to 10. Position exposure, `size × leverage`, must be strictly more than 1% of current funds and strictly less than half of current funds (so `0.01` at 1× is rejected, `0.02` at 1× is accepted, `0.05` at 10× is rejected, `0.04` at 10× is accepted). `client_order_id` is unique per miner (`[A-Za-z0-9_.-]`, up to 64 characters).

#### Submit an order

`POST /positions` with `action` `open`. A resting limit comes back as `position_status: ordered`. A limit that crosses the market fills immediately and comes back as `opened`.

```json
{
  "client_order_id": "btc-long-1",
  "action": "open",
  "pair": "BTCUSDT",
  "order_type": "limit",
  "side": "long",
  "size": "0.05",
  "limit_price": "90000.00000000",
  "leverage": 2,
  "take_profit": "94500.00000000",
  "stop_loss": "88200.00000000",
  "created_at": "2026-11-30T12:00:00Z"
}
```

The response returns `order_id`. Keep it. Cancel and order lookup use this id. `position_id` is omitted while the order is still resting. If the limit fills immediately, `position_status` is `opened` and the same response includes `position_id` (the same value as `order_id`).

```json
{
  "contract_version": "0.1.0",
  "command_id": "…",
  "order_id": "019a…",
  "status": "accepted",
  "position_status": "ordered",
  "accepted_at": "2026-11-30T12:00:00Z"
}
```

From a strategy, return a `PositionIntent` with `action="open"`. The miner posts it, stores `response["order_id"]`, and writes that response under `add` in [`trades.json`](#local-trade-book).

#### Cancel an order

Cancel only while the order is still unfilled (`ordered`). `POST /positions` again with `action` `cancel` and `order_id` set to the id from the submit response. The API withdraws the resting order, releases reserved margin, and returns `position_status: cancelled`.

```json
{
  "client_order_id": "btc-long-1-cancel",
  "action": "cancel",
  "pair": "BTCUSDT",
  "order_type": "limit",
  "order_id": "<order_id>",
  "created_at": "2026-11-30T12:05:00Z"
}
```

A filled order is rejected with `order_not_cancellable` (HTTP 409). Close that position with `action` `close` and the same id. A successful cancel or close is recorded under `delete` in [`trades.json`](#local-trade-book).

#### Check an order

`GET /positions/{order_id}` with the same signature headers (`Idempotency-Key` omitted). The body includes `order_id`, `status`, pair, side, limit, reserved margin, and leverage.

`status` values:

| Status | Meaning |
| --- | --- |
| `ordered` | Resting, unfilled. This is the only status you can cancel |
| `opened` | Filled. The body includes `position_id` |
| `cancelled` | Unfilled order withdrawn |
| `closed` | Position exited |
| `liquidated` | Position liquidated |

`GET /positions/{order_id}/events?after_sequence=0` returns the lifecycle (`position.open_requested`, `position.open_filled`, `position.open_cancelled`, and later exit events). Pass the last `sequence` you have already seen as `after_sequence`.

A resting or cancelled order has `order_id` and no `position_id`. When `status` is `opened`, `closed`, or `liquidated`, the body includes `position_id`. That value equals `order_id`. Use it for the position read below.

#### Check a position

`GET /positions/{position_id}` with the `position_id` from the filled order. The same signature headers apply. A filled position includes `entry_price`, `quantity`, `open_fee`, `take_profit`, `stop_loss`, leverage, and `status: opened`.

Public history of closed and liquidated trades is `GET /miners/{miner_id}/closed-positions` (unsigned). The live book `GET /miners/{miner_id}/positions` is not part of the miner flow; miners read their own orders and positions by id.

#### Local trade book

The bundled miner writes every successful order and position API response to `trades.json` at the subnet repo root (`../trades.json` from `neurons/`). The file is created when the miner starts, so you can open it in the subnet tree and watch the book change. It is gitignored.

Orders are keyed by `order_id` under three operations:

| Op | When it is written |
| --- | --- |
| `add` | An `open` command is accepted |
| `update` | A later events read shows a fill or another non-terminal change |
| `delete` | A `close` or `cancel` is accepted, or the order reaches `closed`, `cancelled`, or `liquidated` |

Each entry keeps the API body as `response`, plus `recorded_at` and the highest event `sequence` seen for that order. A later write for the same order and operation replaces the previous entry. `update` is skipped once the order is under `delete`.

```json
{
  "add": {
    "019a…": {
      "order_id": "019a…",
      "recorded_at": "2026-11-30T21:00:00Z",
      "sequence": 0,
      "response": {
        "contract_version": "0.1.0",
        "command_id": "…",
        "order_id": "019a…",
        "status": "accepted",
        "position_status": "ordered",
        "accepted_at": "2026-11-30T21:00:00Z"
      }
    }
  },
  "update": {},
  "delete": {}
}
```

On startup the miner reloads orders that are in `add` or `update` and not in `delete`, and continues polling them. Terminal statuses are not resumed.

#### Strategies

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

Testnet can be used for connection testing (`--subtensor.network test`). Point `API_BASE_URL` in `subnet/.env` at a reachable simulation API. Strategy quality is the validator’s local score of API miner performance (`tas-score/1.2.0`).

## Scoring

There is no single “best” trading style. The API stores miner actions, status, and performance. Validators fetch `GET /miners`, score locally (`scoring_version = tas-score/1.2.0`), bind by `miner_uid` (fallback: hotkey), then set on-chain weights. The API syncs resulting metagraph incentives back into Mongo as each miner’s `weight`. If scoring finds **zero eligible miners**, validators **skip** `set_weights` (safe no-weight policy). Equity candles (`/miners/equity-histories`) are for charts. They are not scoring inputs.

Each miner row supplies the fields the formula reads: `initial_funds`, `equity`, `realized_pnl`, `max_risk_percent`, `drawdown_percent`, `daily_pnl_percent`, `daily_risk_percent`, `funds_ema_1d`, `registered_at`, `last_accepted_command_at`, `opened_position_count`, and `idle_since`. The row also carries `unrealized_pnl`, `balance`, and `open_position_count`. Those three are not separate inputs.

How a row is read:

- `initial_funds` defaults to 10 000 when missing. `equity` falls back to `current_equity`, then to initial funds. `realized_pnl` defaults to 0.
- Open-book PnL is `equity − initial_funds − realized_pnl`. The published `unrealized_pnl` is that same quantity. The formula recomputes it and does not read the field.
- `balance` is spendable cash after margin locked in opened positions. Equity is already initial funds plus realized PnL plus open-book PnL, so balance is not scored again.
- `max_risk_percent`, `drawdown_percent`, `daily_pnl_percent`, and `daily_risk_percent` are percent points. `25` means 25% and is divided by 100 before use.
- `funds_ema_1d` missing uses initial funds.
- `opened_position_count` is filled positions only. Missing or 0 means the book is flat. `open_position_count` includes resting orders and does not stop idle decay.
- `idle_since` falls back to `last_position_closed_at`, then to `registered_at`. It is the last close or liquidation, or registration when the miner has never held a position.

Three rules sit on top of that performance score:

- **Exposure.** A new order is rejected (`exposure_limit`) unless `size × leverage` is strictly more than 1% of current funds and strictly less than half of current funds. `size` is a fraction of funds in `(0, 1]`, and leverage is an integer from 1 to 10. `0.01` at 1× is `0.01` and is rejected. `0.02` at 1× is `0.02` and is accepted. `0.05` at 10× is `0.50` and is rejected. `0.04` at 10× is `0.40` and is accepted.
- **Idle decay.** With no opened position, the score stays whole for 3 hours from `idle_since`, then falls in a straight line to zero over the next 8 hours (zero at 11 hours). An opened position keeps the full score.
- **Weights.** Eligible miners share emissions in proportion to raw score.

Each miner receives a non-negative **raw** score from the live account. **I** is `initial_funds` (default 10 000). **E** is `equity`. **R** is `realized_pnl`. **U = E − I − R** is the open-book PnL. **M** is `funds_ema_1d`, the account’s equity EMA.

```math
pnl₃₀ = (E − I) / I                 (0 when I = 0)
realized_return = R / I
unrealized_return = U / I

dd₃₀ = max(max_risk_percent, drawdown_percent, 0) / 100

S = { realized_return, unrealized_return } where |s| > 10⁻⁸

G⁺ = Σ max(s, 0),    G⁻ = Σ |min(s, 0)|    over s ∈ S

pf₃₀ = G⁺ / G⁻                  when G⁻ > 0
       10                       when G⁻ = 0 and G⁺ > 0
       0                        otherwise

wr₃₀ = |{ s ∈ S : s > 0 }| / |S|    (0 when S is empty)

cons = (M − I) / I                  (0 when I = 0)
trend₃₀ = daily_pnl_percent / 100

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

**dd₃₀** is the account’s worst peak-to-equity loss (`max_risk_percent`) or the live `drawdown_percent` when that is deeper. Both MAR and ρ use that figure. Win rate and profit factor use the realized book and the open book as two returns, so a closed loss is not hidden by an open gain. A return whose absolute value is at most 10⁻⁸ is left out of **S**. **cons** is the return of `funds_ema_1d` against initial funds. **trend₃₀** is today’s equity return, `daily_pnl_percent / 100`. **g_pf** is the logistic of ln(p), which simplifies to p / (p + 1).

The same EMA return scales the score:

```math
R_ema = (M − I) / I                 (0 when I = 0)

m_ema = 0.95                        when 1 + R_ema ≤ 10⁻⁶
        1 + λ · clamp( ln(1+R_ema) / ln(1 + R_ref) , −1, 1 )
                                    otherwise

raw_base = max(m_ema · score₃₀, 0)
```

Idle decay applies only while the miner has no opened position. A resting order does not count as opened. The idle clock starts at the last close or liquidation, or at registration when the miner has never held a position.

```math
t_idle = now − t_anchor

d = 1                              when a position is opened, or t_idle ≤ 3h
    1 − (t_idle − 3h) / 8h         when 3h < t_idle < 11h
    0                              when t_idle ≥ 11h

raw = 0                            when eliminated, or d = 0
      raw_base · d                 otherwise
```

At exactly 3 hours the score is still the full `raw_base`. It then falls in a straight line and reaches 0 at 11 hours. A fully decayed miner is not eligible (`reason = idle`) until they open a position again.

Constants in live code (`tas-score/1.2.0`):

```math
ε = 10⁻⁹
sample cutoff = 10⁻⁸
M_mar = 3,    K_mar = 2
C_max = 1,    K_c = 0.5,    C_pen = 2
T_max = 0.5,  T_scale = 0.05
α = 4,        p = 2
λ = 0.05,     R_ref = 1
T_grace = 3 h,   T_decay = 8 h
```

Elimination sets **raw = 0**. A miner is eliminated when any of these holds:

- **ruin** — equity ≤ 0, or **pnl₃₀** ≤ −1. That return is **(E − I) / I**, which is realized PnL plus unrealized PnL over initial funds.
- **daily risk** — `daily_risk_percent / 100` > 0.25 (today’s peak-to-current equity drawdown). A value of exactly 0.25 stays eligible.
- **inactivity** — more than 12 hours since the last accepted command, or since registration when no command has been accepted. A gap of exactly 12 hours stays eligible.

Eligible miners are those with **raw > 0**. Everyone else has weight 0. Weights are each eligible score divided by the sum of eligible scores:

```math
Σ = Σ sⱼ over eligible miners

Σ = 0  →  no weights; set_weights is skipped
wᵢ = sᵢ / Σ
```

After binding to metagraph UIDs (`miner_uid` when that slot still holds the miner hotkey, otherwise the hotkey’s index), the bound weights are divided by their sum again. Chain submission quantizes them to `u16`.

These formulas are what `Tensorader/scoring.py` computes from `GET /miners`.

#### Performance

Miners are encouraged to keep a position open inside the exposure cap and to compound edge under the drawdown constraints. A flat book starts losing score after 3 hours and is unscored after 11 hours. Realized losses still count against win rate and profit factor while a position is open. Start from `DemoLimitStrategy`, then replace it with your own module under `Tensorader/strategy/`. Use the public dashboard and score snapshots to compare miners. The API builds those snapshots from the same account fields, not from equity candles.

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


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

Tensorader is a Bittensor subnet for simulated algorithmic trading. Miners submit signed position intents to a shared simulation API; the API marks positions to live market feeds and tracks equity. Validators score each miner's live performance locally (`tas-score/1.5.0`) and set on-chain weights. The API publishes the same formula as score snapshots for the dashboard.

Positions travel over **signed HTTPS** to the Tensorader API. Neurons target **Bittensor 11** (`SyncClient` + `SetWeights`); the old Axon/Dendrite/Synapse stack is not used.

The simulation contract is versioned (`0.1.0` / scoring `tas-score/1.5.0`). Public API base:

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

The validator loads `API_BASE_URL` from `subnet/.env`, fetches `GET /miners`, and scores those performance rows locally (`tas-score/1.5.0`). It does not read `/miners/equity-histories`. Eligible raw scores are normalized and submitted with `set_weights`. If no miner is eligible, `set_weights` is skipped.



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

#### List your orders and positions

`GET /positions` with the same signature headers (`Idempotency-Key` omitted) returns every order for the signing hotkey, oldest first. The server takes the hotkey from the verified signature, so you only ever see your own book. Each item has the fields above plus `order_id`. Filled items (`opened`, `closed`, `liquidated`) also have `position_id`. Narrow it with one or more `status` params, e.g. `GET /positions?status=ordered&status=opened`. The query string is not part of the signed path.

```python
# TensoraderAPIClient (Tensorader/client.py)
client.list_orders()                              # everything
client.list_orders(status=["ordered", "opened"])  # live only
```

Public history of closed and liquidated trades is `GET /miners/{miner_id}/closed-positions` (unsigned). The full book `GET /miners/{miner_id}/positions` is for the dashboard and admin panel only.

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

Testnet can be used for connection testing (`--subtensor.network test`). Point `API_BASE_URL` in `subnet/.env` at a reachable simulation API. Strategy quality is the validator’s local score of API miner performance (`tas-score/1.5.0`).

## Scoring

There is no single “best” trading style. The API stores miner actions, status, and performance. Validators fetch `GET /miners`, score locally (`scoring_version = tas-score/1.5.0`), bind by `miner_uid` (fallback: hotkey), then set on-chain weights. The API syncs resulting metagraph incentives back into Mongo as each miner’s `weight`. If scoring finds **zero eligible miners**, validators **skip** `set_weights` (safe no-weight policy). Equity candles (`/miners/equity-histories`) are for charts. They are not scoring inputs.

Each miner row supplies the fields the formula reads: `initial_funds`, `equity`, `realized_pnl`, `max_risk_percent`, `drawdown_percent`, `daily_risk_percent`, `registered_at`, `opened_position_count`, `idle_since`, `closed_trade_count`, and `winning_trade_count`. The row also carries `unrealized_pnl`, `balance`, `open_position_count`, `funds_ema_1d`, `daily_pnl_percent`, and `last_accepted_command_at`. Those are not score inputs.

How a row is read:

- `initial_funds` defaults to 10 000 when missing. `equity` falls back to `current_equity`, then to initial funds. `realized_pnl` defaults to 0.
- Open-book PnL is `equity − initial_funds − realized_pnl`. The published `unrealized_pnl` is that same quantity. The formula recomputes it and does not read the field.
- `balance` is spendable cash after margin locked in opened positions. Equity is already initial funds plus realized PnL plus open-book PnL, so balance is not scored again.
- `max_risk_percent`, `drawdown_percent`, and `daily_risk_percent` are percent points. `25` means 25% and is divided by 100 before use.
- `closed_trade_count` is every close, including a scratch. `winning_trade_count` is the closes whose realized PnL after fees, slippage, and funding is positive. Missing counts are 0.
- `opened_position_count` is filled positions only. Missing or 0 means the book is flat. `open_position_count` includes resting orders and does not stop idle decay.
- `idle_since` falls back to `last_position_closed_at`, then to `registered_at`. It is the last close or liquidation, or registration when the miner has never held a position.
- `strategy_opens` is a capped list of filled-open fingerprints (`t`, `pair`, `side`, `lev`, `size`) used for copy-trading detection. Missing lists are treated as empty.

Exposure still gates orders. A new order is rejected (`exposure_limit`) unless `size × leverage` is strictly more than 1% of current funds and strictly less than half of current funds. `size` is a fraction of funds in `(0, 1]`, and leverage is an integer from 1 to 10.

Each miner receives a non-negative **raw** score from the live account. **I** is `initial_funds` (default 10 000). **E** is `equity`. **R** is `realized_pnl`. **U = E − I − R** is the open-book PnL. **a** is `now − registered_at`.

```math
pnl = (E − I) / I                         (0 when I = 0)

n₀ = closed_trade_count
w₀ = min(winning_trade_count, n₀)

n = n₀ + 1,   w = w₀ + 1_{U > 0}         when a position is filled
    n₀,       w₀                          when the book is flat

π = max(pnl, 0) / (max(pnl, 0) + 0.25)
ω = (w + 8) / (n + 16)
γ = n / (n + 10)
avg = max(pnl, 0) / max(n, 1)
ε = avg / (avg + 0.001)

d = max(max_risk_percent, drawdown_percent, 0) / 100
r = max(daily_risk_percent, 0) / 100
φ_dd   = max(0, 1 − d / 0.20)²
φ_risk = max(0, 1 − r / 0.15)²

t_idle = now − t_anchor
δ = 1                          when a position is filled
    exp(−t_idle / 1h)          when the book is flat

φ_orig = originality from strategy_opens lead/lag similarity
         (1 when no copy evidence; lower for lagged copycats)

raw = 0                        when a < 1h, or E ≤ 0, or pnl ≤ −1
      π · ω · γ · ε · φ_dd · φ_risk · δ · φ_orig
                               otherwise
```

**pnl** is lifetime return on initial funds. A +0.10% account has π ≈ 0.004. A +30% account has π ≈ 0.545. Profit is not divided by drawdown, so a fee-sized drawdown cannot push the profit term to its ceiling.

**ω** is a win rate pulled toward a coin flip by 16 imaginary trades, 8 of them wins. It is used directly: about 0.5 under the prior, and approaches 1 only as the rate reaches 100%. There is no hard zero at a 50% win rate, so a profitable low-hit-rate book can still score. **γ** is 0 with no samples, 0.5 at 10 samples, and 0.8 at 40. Every filled open position is one extra sample, a win when that book is positive and a loss otherwise, including bags smaller than 0.5% of funds.

**ε** is return per sample. Many tiny wins that barely move the account keep avg near 0, so ε stays near 0. About 0.1% account return per sample yields ε = 0.5. This is the anti-churn term: high win rate without account progress does not pay.

**φ_dd** uses the worse of the lifetime peak-to-equity loss and the live drawdown. It is 1 at zero, about 0.56 at 5%, 0.25 at 10%, and 0 at 20%. **φ_risk** is the same shape on today’s peak-to-current giveback, and it reaches 0 at 15%. Neither penalty is a cliff that resets at midnight.

**δ** is 1 while a position is filled. A resting order does not count. There is no grace period: one hour flat leaves about 37% of the score, and three hours flat leaves about 5%. The clock starts at the last close or liquidation, or at registration when the miner has never held a position. Parking a small underwater bag still keeps δ = 1, but that bag is a loss sample in ω.

**φ_orig** penalizes copy trading. Validators compare each miner’s `strategy_opens` against peers. An open matches a prior peer open when pair, side, leverage (±1), and exposure size (within 25%) agree and the lag is between 2 seconds and 15 minutes. With at least 8 opens, if a miner’s lagged match rate against another miner clears 50% and is higher than the reverse rate, that miner is the follower. Soft match rates near 50% barely move the score; rates at or above 85% with enough matches drive φ_orig toward 0. The leader is not penalized for being copied.

Raw is 0 for the first hour after registration (`reason = warmup`), including at 59 minutes. At exactly one hour the product applies. Drawdown recorded during that hour still counts afterward. Raw is also 0 on ruin: equity ≤ 0, or pnl ≤ −1 (`reason = ruin`).

One coldkey is paid its best hotkey only. The winner is the highest raw score, then the lexicographically smaller hotkey. The other hotkeys keep their raw score for display and receive weight 0 (`reason = coldkey`).

Eligible miners are those with **raw > 0** and no reason. Weights are each eligible score divided by the sum of eligible scores:

```math
Σ = Σ sⱼ over eligible miners

Σ = 0  →  no weights; set_weights is skipped
wᵢ = sᵢ / Σ
```

After binding to metagraph UIDs (`miner_uid` when that slot still holds the miner hotkey, otherwise the hotkey’s index), the bound weights are divided by their sum again. Chain submission quantizes them to `u16`.

These formulas are what `Tensorader/scoring.py` computes from `GET /miners`. The API snapshot uses the same function.

#### Performance

Keep a filled position inside the exposure cap, grow account equity with real edge per trade, and give as little drawdown back as possible. A flood of tiny wins, a single winning close, or a book that is flat for hours does not hold a score. Start from `DemoLimitStrategy`, then replace it with your own module under `Tensorader/strategy/`. Use the public dashboard and score snapshots to compare miners. The API builds those snapshots from the same account fields, not from equity candles.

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


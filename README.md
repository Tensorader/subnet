<div align="center">

<img src="Tensorader/assets/logo.png" alt="Tensorader" width="160" height="160" />

# Tensorader - Decentralized AI Trading Intelligence 
[Website](https://tensorader.com)
</div>

---

- [Intro](#intro)
- [Installation](#installation)
- [Mining](#mining)
- [Scoring](#scoring)
- [Disclaimer](#disclaimer)
- [License](#license)

## Intro

Tensorader is a Bittensor subnet for simulated algorithmic trading. Miners submit signed position intents to a shared simulation API; the API marks positions to live market feeds and tracks equity. Validators score each miner's live performance locally (`tas-score/1.8.0`) and set on-chain weights. The API publishes the same formula as score snapshots for the dashboard.

Positions travel over **signed HTTPS** to the Tensorader API. Neurons target **Bittensor 11** (`SyncClient` + `SetWeights`); the old Axon/Dendrite/Synapse stack is not used.

The simulation contract is versioned (`0.1.0` / scoring `tas-score/1.8.0`). Public API base:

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

The validator loads `API_BASE_URL` from `subnet/.env`, fetches `GET /miners`, and scores those performance rows locally (`tas-score/1.8.0`). The top 21 eligible raw scores are normalized and submitted with `set_weights`; every other UID gets 0. The miner coldkey `5GLUhCyZALfdUjmZQJuLFKcRqsikNRCRncTMZvoxB6oHNWVU` is scored with the others and then given weight 0. If no miner is eligible, `set_weights` is skipped. While `mining_stop` is on, validators do not score: every UID of that coldkey gets weight 1 (split equally when there are several), whether or not it has a validator permit, and every other UID gets 0.



#### Configure


| Env / flag                                              | Meaning                                                                                                               |
| ------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------- |
| `API_BASE_URL` (in `subnet/.env`) / `--neuron.api_base` | API base URL (default `https://tensorader.com/api/v1`; non-loopback HTTP requires `TENSORADER_ALLOW_INSECURE_HTTP=1`) |
| `TENSORADER_STRATEGY` / `--strategy`                    | Strategy class from `Tensorader.strategy` (default `IdleStrategy`)                                                    |




## Mining

After on-chain registration, the API discovers miners automatically by syncing the subnet metagraph (hotkey, coldkey, uid). Miner rows come from that sync. Each miner runs a pluggable strategy that emits zero or more signed position commands. The simulation API fills limits against the live Hyperliquid BTC perp (mark and best bid/ask over its websocket), marks open positions, and tracks equity.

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

The only supported pair is `BTCUSDC`; any other `pair` is rejected with `invalid_position` (`pair_not_supported`). `size` is a fraction of current funds in `(0, 1]`. Leverage is an integer from 1 to 10. Position exposure, `size × leverage`, must be strictly more than 1% of current funds and strictly less than half of current funds (so `0.01` at 1× is rejected, `0.02` at 1× is accepted, `0.05` at 10× is rejected, `0.04` at 10× is accepted). Every `open` must include `stop_loss`, 2% to 10% (inclusive) away from `limit_price`: below it for a long, above it for a short. An open without `stop_loss`, or with one outside that range, is rejected with `invalid_position`. The bundled `PositionIntent` sets `stop_loss` 5% away when a strategy leaves it empty, and refuses to send one outside the range. `client_order_id` is unique per miner (`[A-Za-z0-9_.-]`, up to 64 characters). If the API has no fresh market price (for example while its exchange feed reconnects), the open is rejected with `price_stale` (503) and nothing is recorded, so resending the same order is safe. Transient errors (`price_stale`, `rate_limited`, `metagraph_unavailable`) carry `retryable: true`, `retry_after_seconds`, and a `Retry-After` header. The bundled client resends them automatically (up to 2 times) and the miner logs a single warning if the order still is not placed, then tries again on the next tick.

#### WebSocket (recommended)

The bundled miner opens one signed WebSocket, `wss://tensorader.com/api/v1/ws/miner`,
at start-up (`Tensorader/stream.py`, `MinerStream`). Over it the API pushes your
order events (fills, TP/SL, liquidations, closes), and the miner sends its
signed commands. The API does not send prices to miners. REST polling of
`/positions/{id}/events` stops, so the miner stays far below the REST limit of
1000 requests per hour. If the socket drops, the miner falls back to REST and
backfills missed events after it reconnects. Commands keep the same
Idempotency-Key whichever path delivers them, so a resend is never doubled.

Strategies should price orders with `fetch_price(pair)` (from `Tensorader.strategy`):
it returns the Hyperliquid perp book mid (`BTCUSDC` → coin `BTC`) from the miner's own
`bbo` websocket stream, the same venue the API prices fills on.
The validator reads miner rows from
`/v1/ws/miners?strategy_opens=1&encoding=gzip` (`LeaderboardStream`, which
authenticates with the validator hotkey in its first frame) and falls back to a
signed `GET /miners`. Only hotkeys with a validator permit receive
`strategy_opens`. `TENSORADER_USE_WEBSOCKET=false` turns both sockets off.

#### Submit an order

`POST /positions` with `action` `open`. A resting limit comes back as `position_status: ordered`. A limit that crosses the market fills immediately and comes back as `opened`.

```json
{
  "client_order_id": "btc-long-1",
  "action": "open",
  "pair": "BTCUSDC",
  "order_type": "limit",
  "side": "long",
  "size": "0.05",
  "limit_price": "90000.00000000",
  "leverage": 2,
  "take_profit": "94500.00000000",
  "stop_loss": "85500.00000000",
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
  "pair": "BTCUSDC",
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

History of closed and liquidated trades is `GET /miners/{miner_id}/closed-positions`, signed with your own hotkey (another miner's id answers `404`). The live book is the signed `GET /positions` list above. Miners can only read their own orders, positions and history; the public leaderboard (`GET /miners`) carries summary stats only, without `strategy_opens`.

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
| `DemoLimitStrategy` | `strategy/demo_limit.py` | BTC long at Hyperliquid mid, 2x leverage, TP +5%, SL −2% |


Add a new strategy by creating `Tensorader/strategy/<name>.py` with a `*Strategy` class that implements `next_intents(context)`. It is discovered automatically; pass the class name to `--strategy`. An unknown name logs an error and exits.

One machine can run multiple miners with different hotkeys (separate processes / wallets).

#### Testnet

Testnet can be used for connection testing (`--subtensor.network test`). Point `API_BASE_URL` in `subnet/.env` at a reachable simulation API. Strategy quality is the validator’s local score of API miner performance (`tas-score/1.8.0`).

## Scoring

There is no single “best” trading style. The API stores miner actions, status, and performance. Validators fetch `GET /miners`, score locally (`scoring_version = tas-score/1.8.0`), bind by `miner_uid` (fallback: hotkey), then set on-chain weights. The API syncs resulting metagraph incentives back into Mongo as each miner’s `weight`. If scoring finds **zero eligible miners**, validators **skip** `set_weights` (safe no-weight policy). Equity candles (`GET /miners/{id}/candles`) are for the dashboard chart. They are not scoring inputs.

Performance $P$ is measured on two horizons: the last $15$ days, which counts most, and an all-time EMA, which counts less. The raw score is $P$ times four penalty factors, each in $[0, 1]$. Any one of them near zero collapses the score.

```math
P \;=\; 0.7\, P_{15\mathrm{d}} + 0.3\, P_{\mathrm{ema}}
\qquad
P_h \;=\; \pi_h \cdot \omega_h \cdot \gamma_h \cdot \varepsilon_h
```

```math
s \;=\; P \cdot \varphi_{\mathrm{dd}} \cdot \varphi_{\mathrm{risk}} \cdot \delta \cdot \varphi_{\mathrm{orig}}
```

$s = 0$ during the first hour after registration, and on ruin. `Tensorader/scoring.py` computes this from `GET /miners`. The API snapshot uses the same function.

### Inputs

Each miner row supplies the fields the formula reads: `initial_funds`, `equity`, `realized_pnl`, `max_risk_percent`, `drawdown_percent`, `daily_risk_percent`, `registered_at`, `opened_position_count`, `idle_since`, `closed_trade_count`, `winning_trade_count`, `equity_15d_ago`, `closed_trade_count_15d`, `winning_trade_count_15d`, `funds_ema_1d`, and `strategy_opens`. The row also carries `unrealized_pnl`, `balance`, `open_position_count`, `funds_ema_1h_9`, `funds_ema_1h_26`, `funds_ema_4h_9`, `funds_ema_4h_26`, `daily_pnl_percent`, and `last_accepted_command_at`. The 1h and 4h EMAs are stored on the snapshot but do not change the score. `funds_ema_1d` is the equity EMA kept on the miner since registration (1440 one-minute periods); it is the all-time EMA in $P_{\mathrm{ema}}$. Validators read `equity` as the API computes it, open positions included, and never fetch open positions. `funds_ema_1h_9` and `funds_ema_1h_26` are EMA 9 and EMA 26 of equity on 1-hour bars. `funds_ema_4h_9` and `funds_ema_4h_26` are the same periods on 4-hour bars, including the bar that is still forming.

| Symbol | Source |
| --- | --- |
| $I$ | `initial_funds`, default $10{,}000$ |
| $E$ | `equity`, else `current_equity`, else $I$ |
| $E_{15\mathrm{d}}$ | `equity_15d_ago`: equity when the 15-day window began, or $I$ for a newer book |
| $M$ | `funds_ema_1d`, default $I$ |
| $R$ | `realized_pnl`, default $0$ |
| $U$ | open-book PnL, $E - I - R$ |
| $a$ | $`\mathrm{now} - \texttt{registered\_at}`$ |
| $n_0$ | `closed_trade_count` |
| $w_0$ | $`\min(\texttt{winning\_trade\_count},\, n_0)`$ |

How a row is read:

- Percent fields are percent points. $25$ means $`25\%`$ and is divided by $100$ before use.
- $U$ is recomputed from $E$, $I$, and $R$. The published `unrealized_pnl` is the same quantity and is not read.
- `balance` is spendable cash after margin locked in opened positions. Equity already includes that PnL, so balance is not scored again.
- `equity_15d_ago` is checkpointed every 4 hours, so the window is between $15$ days and $15$ days $4$ hours long. `closed_trade_count_15d` and `winning_trade_count_15d` count the closes of the last $15$ days. The previous names `equity_7d_ago`, `closed_trade_count_7d`, and `winning_trade_count_7d` are still read. A row without either set of fields uses $I$ and the lifetime counts.
- $n_0$ counts every close, including a scratch. $w_0$ counts closes whose realized PnL after fees, slippage, and funding is positive. Missing counts are $0$.
- `opened_position_count` is filled positions only. Missing or $0$ means the book is flat. `open_position_count` includes resting orders and does not stop idle decay.
- `idle_since` falls back to `last_position_closed_at`, then to `registered_at`. It is the last close or liquidation, or registration when the miner has never held a position.
- `strategy_opens` is the newest $100$ filled-open fingerprints (`t`, `pair`, `side`, `lev`, `size`). `size` is exposure as a fraction of initial funds. A missing list is empty.

Exposure still gates orders. A new order is rejected (`exposure_limit`) unless `size × leverage` is strictly more than $`1\%`$ of current funds and strictly less than half of current funds. `size` is a fraction of funds in $(0, 1]$, and leverage is an integer from $1$ to $10$.

### Return

Each horizon has its own return. Profit and loss on the open book are included. The lifetime $\mathrm{pnl}$ is used only for ruin.

```math
r_{15\mathrm{d}} = \dfrac{E - E_{15\mathrm{d}}}{E_{15\mathrm{d}}}
\qquad
r_{\mathrm{ema}} = \dfrac{M - I}{I}
```

```math
\mathrm{pnl}
=
\begin{cases}
\dfrac{E - I}{I} & I > 0 \\[8pt]
0 & I = 0
\end{cases}
\qquad
\pi_h
=
\dfrac{\max(r_h,\, 0)}{\max(r_h,\, 0) + 0.25}
```

$\pi$ saturates slowly. A $`+0.10\%`$ return has $\pi \approx 0.004$. A $`+25\%`$ return has $\pi = 0.5$. A $`+30\%`$ return has $\pi \approx 0.545$. A losing 15-day window sets $P_{15\mathrm{d}} = 0$, which leaves at most the $0.3\, P_{\mathrm{ema}}$ part. Losses do not enter $\pi$; they are handled by $\varphi_{\mathrm{dd}}$, $\varphi_{\mathrm{risk}}$, and ruin.

### Samples and win rate

Closed trades are the sample: the closes of the last $15$ days for $P_{15\mathrm{d}}$, every close for $P_{\mathrm{ema}}$. $n_0$ and $w_0$ below are that horizon's counts. A filled position adds one more, counted as a win only when open-book return is positive. That includes bags smaller than $`0.5\%`$ of funds. When $I = 0$ the open-book return is treated as $0$, so the extra sample is a loss.

```math
(n,\, w)
=
\begin{cases}
\bigl(n_0 + 1,\;\; w_0 + \mathbf{1}_{U > 0}\bigr) & \text{a position is filled and } I > 0 \\[6pt]
(n_0 + 1,\;\; w_0) & \text{a position is filled and } I = 0 \\[6pt]
(n_0,\;\; w_0) & \text{the book is flat}
\end{cases}
```

```math
\omega = \dfrac{w + 8}{n + 16}
\qquad
\gamma = \dfrac{n}{n + 10}
\qquad
\overline{r} = \dfrac{\max(r_h,\, 0)}{\max(n,\, 1)}
\qquad
\varepsilon = \dfrac{\overline{r}}{\overline{r} + 0.001}
```

$\omega$ is the win rate pulled toward a coin flip by $16$ imaginary trades, $8$ of them wins. It is used directly: $0.5$ under the prior, and it approaches $1$ only as the rate reaches $`100\%`$. A profitable low-hit-rate book can still score.

$\gamma$ is $0$ with no samples, $0.5$ at $10$ samples, and $0.8$ at $40$.

$\varepsilon$ is return per sample. Many tiny wins that barely move the account keep $\overline{r}$ near $0$, so $\varepsilon$ stays near $0$. About $`0.1\%`$ account return per sample yields $\varepsilon = 0.5$. High win rate without account progress does not pay.

### Drawdown and daily risk

Both penalties use the same soft curve. $d$ is the worse of the lifetime peak-to-equity loss and the live drawdown. $r$ is today’s peak-to-current giveback.

```math
d = \dfrac{\max(\texttt{max\_risk\_percent},\, \texttt{drawdown\_percent},\, 0)}{100}
\qquad
r = \dfrac{\max(\texttt{daily\_risk\_percent},\, 0)}{100}
```

```math
\varphi_{\mathrm{dd}}
=
\max\!\left(0,\; 1 - \dfrac{d}{0.20}\right)^{\!2}
\qquad
\varphi_{\mathrm{risk}}
=
\max\!\left(0,\; 1 - \dfrac{r}{0.15}\right)^{\!2}
```

$\varphi_{\mathrm{dd}}$ is $1$ at zero drawdown, about $0.56$ at $`5\%`$, $0.25$ at $`10\%`$, and $0$ at $`20\%`$. $\varphi_{\mathrm{risk}}$ reaches $0$ at $`15\%`$ given back today. Neither penalty is a cliff that resets at midnight.

### Idle decay

A filled position keeps the full factor. A resting order does not. While the book is flat the score decays with a one-hour time constant and no grace period. $t_{\mathrm{idle}} = \mathrm{now} - t_{\mathrm{anchor}}$, where $t_{\mathrm{anchor}}$ is `idle_since`.

```math
\delta
=
\begin{cases}
1 & \text{a position is filled} \\[8pt]
\exp\!\left(-\dfrac{t_{\mathrm{idle}}}{1\,\mathrm{h}}\right) & \text{the book is flat}
\end{cases}
```

One hour flat leaves about $`37\%`$ of the score ($1/e$). Three hours flat leaves about $`5\%`$. The clock starts at the last close or liquidation, or at registration when the miner has never held a position. A non-positive gap keeps $\delta = 1$. Parking a small underwater bag still keeps $\delta = 1$, and that bag is a loss sample in $\omega$.

### Originality

$\varphi_{\mathrm{orig}}$ penalizes lagged copy trading. It starts at $1$ and is applied after the other factors, as a multiplier on $s$.

An open matches an earlier peer open when all of the following hold:

- same pair and same side
- leverage differs by at most $1$
- exposure size agrees within $`25\%`$: $`\lvert s_a - s_b \rvert \,/\, \max(s_a, s_b) \le 0.25`$
- the follower opened between $2$ seconds and $15$ minutes later

Let $\rho$ be the share of this miner’s opens that match a prior peer, and $m$ the number of those matches. Both miners need at least $8$ opens. This miner is the follower when $\rho \ge 0.50$ and $\rho$ is at least the reverse rate. The peer with the highest $\rho$ is used; ties break toward more matches, then the lexicographically smaller hotkey. When the two rates are equal and both clear $0.50$, both miners are penalized. A leader whose own rate stays below the follower’s rate keeps $\varphi_{\mathrm{orig}} = 1$.

```math
\eta = \min\!\left(1,\; \max\!\left(0,\; \dfrac{\rho - 0.50}{0.35}\right)\right)
\qquad
c = \min\!\left(1,\; \dfrac{m}{12}\right)
```

```math
\varphi_{\mathrm{orig}}
=
\begin{cases}
1 & \rho \le 0.50 \;\text{ or }\; m = 0 \;\text{ or fewer than } 8 \text{ opens} \\[8pt]
\max(0,\; 1 - \eta \, c)^{\,2} & \text{otherwise}
\end{cases}
```

Rates just above $`50\%`$ barely move the score. A rate of $`85\%`$ or more, with at least $12$ matches, drives $\varphi_{\mathrm{orig}}$ to $0$.

### Eliminations

```math
s
=
\begin{cases}
0 & a < 1\,\mathrm{h} \\[4pt]
0 & E \le 0 \;\text{ or }\; \mathrm{pnl} \le -1 \\[4pt]
0 & d > 10\% \\[6pt]
P \cdot \varphi_{\mathrm{dd}} \cdot \varphi_{\mathrm{risk}} \cdot \delta \cdot \varphi_{\mathrm{orig}} & \text{otherwise}
\end{cases}
```

The first hour after registration is `reason = warmup`, including at $59$ minutes. At exactly one hour the product applies. Drawdown recorded during that hour still counts afterward. Equity at or below zero, or a lifetime return of $`-100\%`$ or worse, is `reason = ruin`.

**Max drawdown above $`10\%`$ eliminates the miner** (`reason = max_drawdown`). $d$ is the worse of the lifetime peak-to-trough loss (`max_risk_percent`) and the live drawdown; exactly $`10\%`$ still scores. `max_risk_percent` never decreases, so elimination is permanent for that registration. The API flags such rows `eliminated: true` (`eliminated_reason: "max_drawdown"`), the dashboard shows them as **Eliminated**, and validators give them weight $0$, also when only the flag is set. An eliminated miner can no longer connect to `/v1/ws/miner`: the API answers `miner_eliminated` and closes with 4403 (an open socket is closed as soon as the miner crosses the line), and the bundled `MinerStream` stops reconnecting.

One coldkey is paid its best hotkey only. The winner is the highest raw score, then the lexicographically smaller hotkey. The other hotkeys keep their raw score for display and receive weight $0$ (`reason = coldkey`). A missing coldkey does not merge that hotkey with anyone else.

### Weights

Eligible miners are those with $s > 0$ and no reason. Let $\mathcal{E}$ be the top $21$ of them by raw score (ties: the lexicographically smaller hotkey). Every miner outside $\mathcal{E}$ gets weight $0$.

```math
w_i
=
\dfrac{s_i}{\displaystyle\sum_{j \in \mathcal{E}} s_j}
```

When $\mathcal{E}$ is empty the sum is $0$, no weights are produced, and `set_weights` is skipped.

The coldkey `5GLUhCyZALfdUjmZQJuLFKcRqsikNRCRncTMZvoxB6oHNWVU` is scored with everyone else and then removed before the top $21$ are chosen, so its weight is $0$ and it does not take a paid slot. The metagraph coldkey is used when the performance row omits it.

After binding to metagraph UIDs (`miner_uid` when that slot still holds the miner hotkey, otherwise the hotkey’s index), the bound weights are divided by their sum again. Chain submission quantizes them to `u16`.

### Mining stop

While the API `mining_stop` config is on, new opens are rejected and open books are flattened. Validators do not score those rows. They set weight $1$ on every UID owned by coldkey `5GLUhCyZALfdUjmZQJuLFKcRqsikNRCRncTMZvoxB6oHNWVU`, including UIDs with a validator permit, and weight $0$ on every other UID. If that coldkey has several UIDs they split $1$ equally. If it has no UID, `set_weights` is skipped. When mining is running again, validators score as usual and that coldkey stays at weight $0$.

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


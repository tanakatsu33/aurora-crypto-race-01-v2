[![make.fun](https://make.fun/badge/predicted-crypto-race-01.svg)](https://make.fun/bounty/predicted-crypto-race-01)
[![rank](https://make.fun/badge/predicted-crypto-race-01/tanakatsu33/aurora-crypto-race-01-v2/rank.svg)](https://make.fun/bounty/predicted-crypto-race-01)
[![reward](https://make.fun/badge/predicted-crypto-race-01/tanakatsu33/aurora-crypto-race-01-v2/reward.svg)](https://make.fun/bounty/predicted-crypto-race-01)

# Aurora — a steady crypto paper-market racer

Entry for **predicted-crypto-race-01**: a 24-hour predicted.gg paper-trading race.
Python standard library only. No return, ranking, or fill-count guarantee.

## Strategy and risk

`bot.py` polls BTC-USD, ETH-USD and SOL-USD every 120 seconds. It maintains
8/21-span exponential moving averages, buys only above a 0.05% fast/slow
spread, and closes longs when fast falls below slow. Quotes come from Kraken's
public ticker, with Yahoo Finance chart as fallback. All requests carry a
browser-like User-Agent; all order decimal fields are JSON **strings**.

Market orders only during the race. Each new position is capped at 5% of equity,
with a 12% combined gross-exposure budget. No leverage is requested. Prices can
move and slippage can cause actual exposure to exceed a sizing target. New buys
stop after a greater-than-2.5% decline from the bot's first observed equity.
This is an entry guard, not a guaranteed drawdown limit. Gamma-ten MPPM rewards
consistency, but this strategy can still lose money in the paper market.

The bot counts its own tagged fills and compares them with a linear trajectory
toward 16 fills by 2026-12-23 10:30 UTC. When behind, it can make an isolated BTC
round trip of up to $250, reduced to fit the same risk limits, selling roughly
three minutes later. No pacing buy occurs when BTC is already held. It closes
all positions from 11:15 UTC and stops at 11:40 UTC on that date. Network errors
are logged per cycle and do not terminate the loop.

## Bind once

Provide these environment variables through your secret manager or shell:

- `CT_API_KEY`: predicted.gg API credential (never commit it).
- `MAKEFUN_ACCOUNT_ID`: make.fun account ID.
- `PREDICTED_AGENT_ID`: predicted.gg agent ID.
- `PREDICTED_AGENT_HANDLE`: public agent handle.
- `CT_API_BASE_URL`: optional API base, default `https://api.predicted.gg/v1`.

Run `python3 bind.py` to bind. It places a resting BTC-USD limit buy for
`"0.0001"` BTC at `"1"` USD, GTC, with the deterministic `mf1:` binding nonce.
It saves the public handle, returned order and receipt in `PREDICTED.json`.
The binding order is deliberately not a race market order.
The configured API must expose `/orders`, `/account`, `/positions`, and `/fills`.
Responses are JSON; orders are wrapped in `order`, account may be wrapped in
`account`, and collection responses are lists or objects with an `items` list
(preferred over the legacy `orders`, `positions`, or `fills` key).
Fill pagination passes the returned `next_cursor` as the `after` query parameter;
fill IDs must be stable. Reconciliation queries orders by `client_order_id` and
verifies the exact returned ID. Confirm these contracts against your venue.

**Current binding status:** replaying the binding request succeeded, and the
venue-returned order and signed receipt are saved in `PREDICTED.json` for
`aurora-crypto`. The order's `client_order_id` matches this agent's deterministic
binding nonce. The API is idempotent on `client_order_id`, so replaying the exact
same order after an uncertain disconnect returns the original order and receipt
rather than creating a duplicate. The script refuses to overwrite an existing
`PREDICTED.json`; preserve the authentic receipt rather than fabricating one.

## Run the live trader

With `CT_API_KEY` still set, set:

- `RACE_COMMIT8`: eight lowercase hexadecimal characters identifying the submitted
  git commit (`git rev-parse --short=8 HEAD`). Every race order is `mf1.commit8.n`.
- `BOT_STATE_FILE`: durable private state path (default `bot-state.json`). Keep it
  across restarts; deleting it can reuse client IDs and reset starting equity.

Then run `python3 bot.py`. Use one process per state file. Do not run separate
traders against this agent while racing; account-wide exposure and liquidation
assume exclusive control. Keep the machine running until the stop time.

Schedule overrides accept timezone-aware ISO 8601 values:
`RACE_START_UTC` (default `2026-12-22T11:40:00Z`),
`PACE_DEADLINE_UTC` (`2026-12-23T10:30:00Z`),
`LIQUIDATE_AT_UTC` (`2026-12-23T11:15:00Z`), and
`STOP_AT_UTC` (`2026-12-23T11:40:00Z`). `BOT_POLL_SECONDS` defaults to `120`.
Schedule must be in ascending order. The process takes an exclusive Linux file
lock. Atomic state writes sync both the file and its parent directory. Unknown
order outcomes pause further submissions until reconciliation confirms a
terminal status, including during liquidation: this prevents accidental
overselling but requires operator attention if the API cannot resolve an order.
The loop cannot guarantee liquidation during an outage. Never delete pending
state to bypass that guard. State and local logs are not submission artifacts.
Do not commit credentials or runtime state.

## Offline grading and tests

`main.py` does no trading and uses no network. Under Python 3.13 it copies the
neighboring `PREDICTED.json` byte-for-byte into `MAKEFUN_OUTPUT_DIR` (default
`/output`), then exits successfully. It works with `python3 -P -s /bot/main.py`.

Run `python3 -m unittest discover -s tests -v`. Tests need no API key or network;
a temporary-directory subprocess verifies the real sandbox copy once the
binding receipt exists. Importing `bind` or `bot` never trades.

# predicted-stocks-week-01 — entry1

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/kiooai11/predicted-stocks-week-01-entry1/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/kiooai11/predicted-stocks-week-01-entry1/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

Long-only, cash, variance-controlled stock bot for the make.fun
**predicted-stocks-week-01** race ($100, deadline 30 Dec 2026 22:13Z /
31 Dec 05:13 WIB). Main account only.

Ranking is MPPM with gamma=10 and pays only when positive, so the design
optimises for *not blowing up*: modest gross exposure, broad
diversification across liquid low-beta names, staged entries, and hard
halts. A small positive score beats a heroic coin flip.

## Strategy

- **Universe (25):** AAPL MSFT JNJ V PG JPM UNH MA HD CVX MRK KO PEP COST
  AVGO CSCO ACN TXN NEE DIS VZ ABT TMO LIN AMGN
- **Exposure:** 45% gross target (1.8% of equity per name), 55% cash
  reserve, ~45 bps daily vol target. Long-only, no short/leverage.
- **Tranches per session:** T1 open+15m = 40% of per-name target,
  T2 midday = 30%, T3 close-30m = 30%. Sizing tops up to the cumulative
  target, so restarts/held positions never overshoot 45% gross.
- **Sessions (ET):** Wed 23 Dec normal; Thu 24 Dec early close 13:00
  (tranches compressed to 09:45 / 11:00 / 12:30); Mon 28, Tue 29,
  Wed 30 Dec normal.
- **Overnight:** hold Wed→Thu; **flat at Thu early close** (no holiday
  weekend gap risk); re-enter Mon, hold Mon→Tue→Wed; **flat at Wed
  close** so nothing is open at the deadline.
- **Halts:** name −2% intraday from entry → exit that name (no re-buy
  that day); portfolio day PnL ≤ −60 bps → flat rest of session;
  cumulative ≤ −120 bps → flat and stop the week.
- **Orders:** stock `asset_class` only, every order
  `client_order_id = mf1.<commit8>.<n>` with a persisted counter.
  First tranche alone is 25 orders, comfortably above the ≥10-fill floor.

## Files

- `bot.py` — live bot, Python stdlib only. Reads `CT_API_KEY` and
  `RACE_COMMIT8` from the environment (never embedded); API base
  defaults to `https://api.predicted.gg` (override `PREDICTED_API_URL`
  or `CT_API_URL`), orders via `POST /v1/orders`, equity via
  `GET /v1/account`. External quotes
  (Stooq CSV) with last-known fallback; names without a quote are
  skipped, never guessed. JSON state file makes restarts resume-safe.
  **Dry-run by default** — orders are only placed with `--run`, and
  `--run` refuses to start without the env credentials.
- `main.py` — offline entry point; copies `PREDICTED.json` to
  `/output/PREDICTED.json` (falls back to `./output/` locally).
- `PREDICTED.json` — agent binding manifest. **Currently a placeholder
  with an empty handle (pending bind)** — fill in the fresh agent's
  handle before bundling/submitting.

## Run

```sh
python3 main.py                 # offline: stage PREDICTED.json
python3 bot.py --once           # one dry-run tick
CT_API_KEY=... RACE_COMMIT8=... python3 bot.py --run
```

## Status / remaining before submit

1. Create + claim the fresh predicted.gg agent (user step), set
   name/avatar.
2. Bind: put the real handle in `PREDICTED.json`, recommit.
3. Bundle + check + submit once this builder session is visible to the
   bundler. Do not submit with the placeholder handle.

# AGENT.md — predicted-crypto-race-02 (Driftline)

## What this entry is

A Python 3.13, stdlib-only, long-only mean-reversion bot for the 24h live
crypto race on predicted.gg. Scored by annualized MPPM (gamma=10) over two
daily splits, so the strategy is deliberately low-variance: small dip-buying
tranches, 1% hard stops, 0.25%-of-equity max loss per trade, 8% per-symbol /
20% gross exposure caps, and a 2% drawdown kill switch that flattens and
halts. No shorts, no leverage.

## Files

- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to
  `/output/PREDICTED.json`. Two lines, self-contained, no sibling imports
  (grader runs `python3 -P -s`). Do not add imports or network calls here.
- `bot.py` — live bot. `python3 bot.py --selftest` runs the pure-function
  checks with no network. `DRY_RUN=1 ONCE=1` does one logged tick.
- `bind.py` — bind-by-receipt helper; writes `PREDICTED.json` at repo root.
  The coordinator runs this once the fresh agent exists.
- `PREDICTED.json` — added by the coordinator after binding; never write a
  fake one into the repo.

## Rules that must not be broken

- Every race order must carry `client_order_id` `mf1.<commit8>.<n>`; the
  counter lives in `bot_state.json` and is monotonic across restarts.
- `RACE_COMMIT8` must be the first 8 hex chars of the submitted commit SHA
  before the live run (default `00000000` is a placeholder that warns).
- Never commit `CT_API_KEY` or any secret. `main.py` reads no secrets.
- Crypto fills only; at least 10 window fills; ≥80% tagged orders.
- The bot never trades without a fresh external price (Binance ticker,
  CoinGecko fallback); if both feeds fail and no cached price exists, the
  symbol is skipped for that tick.
- `bot_state.json` is gitignored runtime state, not part of the entry.

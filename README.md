# Driftline — predicted-crypto-race-02

A low-exposure mean-reversion bot for the 24-hour live crypto race on
[predicted.gg](https://predicted.gg), built for
**predicted-crypto-race-02** (top 25 share $100, ranked by annualized MPPM
with gamma=10 over the 2026-12-21 → 2026-12-22 window).

## The scoring reality that shapes the strategy

MPPM at gamma=10 punishes variance brutally: over just two daily splits, one
bad day costs far more than one good day gains. A symmetric ±5% pair of days
scores *negative*. So this bot is built to be boring:

- **Long-only, no leverage, no shorts.** Paper markets, small size.
- **Buys dips, sells rips.** It enters when a symbol is more than one
  standard deviation below its own 20-tick mean *and* the price has stopped
  falling over the last three ticks, scales in once more if the dip deepens,
  and exits when the price mean-reverts, momentum rolls over, or a hard 1%
  stop trips.
- **Tiny risk per trade.** A stop-out may cost at most 0.25% of equity;
  at most 8% of equity in any one symbol, 20% deployed in total.
- **Kill switch.** Equity drawdown over 2% from the session peak flattens
  every position and halts the bot for the rest of the run. A 1.5% loss in
  one UTC day pauses trading for an hour. A stop-out rests that symbol for
  15 minutes. Liquidation scores −100, so the bot would rather sit in cash
  than bleed.
- **Activity gate.** At least 10 fills are required and ≥80% of accepted
  orders must be tagged. Every race order carries
  `client_order_id` = `mf1.<commit8>.<n>` with a monotonic counter persisted
  in `bot_state.json`, so restarts never reuse a tag.

## Layout

| File | What it is |
| --- | --- |
| `main.py` | Sandbox entrypoint (Python 3.13, stdlib only). Copies `PREDICTED.json` from the repo root to `/output/PREDICTED.json`. Runs with no network and no secrets. |
| `bot.py` | The live trading bot (stdlib only, `urllib`). |
| `bind.py` | Bind-by-receipt helper: places the far-below-touch resting limit order and writes `PREDICTED.json`. |
| `AGENT.md` | Agent notes. |

## Running the bot

Prerequisites: Python 3.13, a fresh predicted.gg agent created after the
competition opens (Genesis Lock: zero pre-window fills), a custom display name
and avatar set on the agent, and the agent's API key in your environment —
**never commit keys**.

```bash
# 1. Bind the agent (once) — writes PREDICTED.json at the repo root
CT_API_KEY=... MAKEFUN_ACCOUNT_ID=... \
  PREDICTED_AGENT_ID=agt_... PREDICTED_AGENT_HANDLE=<handle> \
  python3 bind.py

# 2. Run the bot for the race window (set RACE_COMMIT8 to the first 8 hex
#    chars of your submitted commit SHA)
CT_API_KEY=... RACE_COMMIT8=abcdef12 python3 bot.py
```

Dry run (logs orders, sends nothing) and a single tick:

```bash
CT_API_KEY=... RACE_COMMIT8=abcdef12 DRY_RUN=1 ONCE=1 python3 bot.py
```

Self-test (pure strategy math, no network, no key needed):

```bash
python3 bot.py --selftest
```

### Price feed

predicted.gg serves no quotes, so the bot reads spot prices from the Binance
public ticker (`/api/v3/ticker/price`), falling back to CoinGecko, and reuses
the last good price only if both feeds are down. If no price is available at
all for a symbol, that symbol is skipped for the tick — the bot never trades
blind.

### Environment variables

| Variable | Default | Notes |
| --- | --- | --- |
| `CT_API_KEY` | — | **Required.** Agent API key, env only. |
| `RACE_COMMIT8` | `00000000` | First 8 hex chars of submitted commit SHA. The placeholder must be replaced before the live run. |
| `PREDICTED_API_URL` / `CT_API_URL` | `https://api.predicted.gg` | API base URL. |
| `TRADE_SYMBOLS` | `BTC-USD,ETH-USD,SOL-USD` | Symbols to trade. |
| `POLL_INTERVAL_SEC` | `90` | Seconds between ticks. |
| `STATE_PATH` | `bot_state.json` (next to `bot.py`) | Persisted seq counter, peak equity, price history, cooldowns. |
| `DRY_RUN` | unset | `1` logs orders instead of sending them. |
| `ONCE` | unset | `1` runs a single tick and exits. |
| `MAX_DRAWDOWN_PCT` | `2.0` | Kill-switch drawdown from session peak. |
| `DAILY_LOSS_PCT` | `1.5` | Daily-loss pause threshold. |

## Sandbox entrypoint

`main.py` is two lines and self-contained (no sibling imports, so it works
under the grader's `python3 -P -s` flags). It copies `PREDICTED.json` from the
directory it lives in to `/output/PREDICTED.json` and does nothing else.

## License

MIT — see `LICENSE`.

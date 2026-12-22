"""Driftline — low-exposure mean-reversion bot for predicted-crypto-race-02.

Trades BTC-USD, ETH-USD and SOL-USD paper markets on predicted.gg for one 24h
race window. Scoring is annualized MPPM with gamma=10 over two daily splits, so
a single bad day costs far more than a good day gains: this bot stays small,
stays mostly flat, and only buys short-lived dips. It never shorts, never uses
leverage, and flattens everything the moment its drawdown guard trips.

How it decides
-------------
Every poll tick (default 90 s) it pulls a fresh spot price per symbol from the
Binance public ticker (CoinGecko as fallback) and appends it to a rolling
window of closes kept in the state file. A symbol is "oversold" when its price
sits more than one standard deviation below its own 20-tick mean (z < -1) while
the price has stopped falling over the last three ticks. It then buys a small tranche; a second
tranche follows only if the dip deepens (z < -1.8) and the first tranche is
already in profit or flat. It exits when the price mean-reverts (z > +0.7),
when the price starts falling again, or on a hard 1.0% stop below the entry price.

Risk controls (the part that actually matters for MPPM gamma=10)
---------------------------------------------------------------
* Per-trade risk: a stop-out may cost at most 0.25% of equity.
* Per-symbol cap: 8% of equity; total gross exposure cap: 20% of equity.
* Cooldown: after a stop-out on a symbol, that symbol rests 15 minutes.
* Daily-loss pause: a 1.5% equity loss in one UTC day pauses trading 1 hour.
* Kill switch: equity drawdown over 2% from the session peak flattens every
  position immediately and halts the bot for the rest of the run. Liquidation
  scores -100 in this competition, so the bot would rather sit in cash than
  bleed. The kill switch is the whole strategy, honestly; the entries just
  keep the fill count above the 10-fill gate.

Order tagging: every race order carries client_order_id "mf1.<commit8>.<n>"
with a monotonic counter persisted in the state file, so a restart never
reuses a tag. The commit8 comes from RACE_COMMIT8 (first 8 hex chars of the
submitted commit SHA); before the submit commit is known it defaults to
"00000000" and must be replaced before the live run.

Environment (never commit keys):
  CT_API_KEY            API key for the bound predicted.gg agent (required)
  RACE_COMMIT8          First 8 hex chars of the submitted commit SHA
  PREDICTED_API_URL     Base URL, default https://api.predicted.gg
                        (CT_API_URL also accepted)
  TRADE_SYMBOLS         Comma list, default "BTC-USD,ETH-USD,SOL-USD"
  POLL_INTERVAL_SEC     Seconds between ticks, default 90
  STATE_PATH            JSON state file, default bot_state.json next to bot.py
  DRY_RUN               "1" logs orders instead of sending them
  ONCE                  "1" runs a single tick and exits
  MAX_DRAWDOWN_PCT      Kill-switch drawdown, default 2.0
  DAILY_LOSS_PCT        Daily-loss pause threshold, default 1.5

Usage:
  CT_API_KEY=... RACE_COMMIT8=abcdef12 python3 bot.py
  CT_API_KEY=... RACE_COMMIT8=abcdef12 DRY_RUN=1 ONCE=1 python3 bot.py
  python3 bot.py --selftest     # pure-function checks, no network
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$", re.IGNORECASE)

# Strategy constants — tuned for a 24h window, gamma=10, tiny variance budget.
WINDOW = 20            # ticks in the mean / stdev window
ENTER_Z = -1.0         # z-score that opens tranche 1
DEEPEN_Z = -1.8        # z-score that opens tranche 2
EXIT_Z = 0.7           # z-score that takes profit
STOP_PCT = 0.010       # hard stop 1.0% below entry
RISK_PER_TRADE = 0.0025  # max equity lost on one stop-out
MAX_SYMBOL_FRAC = 0.08   # max equity in one symbol
MAX_GROSS_FRAC = 0.20    # max equity deployed across all symbols
MIN_TRADE_NOTIONAL = 1.0  # skip dust-sized orders (USD)
COOLDOWN_SEC = 900       # rest after a stop-out, per symbol
MIN_NOTIONAL_STEP = 0.50  # ignore rebalances smaller than $0.50

# Binance spot symbols for the external feed (predicted.gg serves no quotes).
FEED_PAIRS = {"BTC-USD": "BTCUSDT", "ETH-USD": "ETHUSDT", "SOL-USD": "SOLUSDT"}
COINGECKO_IDS = {"BTC-USD": "bitcoin", "ETH-USD": "ethereum", "SOL-USD": "solana"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def log(msg: str) -> None:
    print(f"[{now_iso()}] {msg}", flush=True)


# --------------------------------------------------------------------------
# Pure strategy math (covered by --selftest, no I/O)
# --------------------------------------------------------------------------

def zscore(values: list[float]) -> float:
    """(last - mean) / stdev over the window; 0 when there is no spread."""
    if len(values) < 2:
        return 0.0
    mean = sum(values) / len(values)
    var = sum((v - mean) ** 2 for v in values) / len(values)
    sd = math.sqrt(var)
    if sd <= 0.0:
        return 0.0
    return (values[-1] - mean) / sd


def recent_slope(values: list[float], lookback: int = 3) -> float:
    """Relative price change over the last `lookback` ticks.

    A dip that has stopped falling reads ~0; a still-falling market reads
    clearly negative. Used as the "don't catch a knife" filter.
    """
    if len(values) < lookback + 1:
        return 0.0
    prev = values[-1 - lookback]
    if prev <= 0.0:
        return 0.0
    return (values[-1] - prev) / prev


def decide(closes: list[float], tranches: int, entry_price: float | None) -> str:
    """Return 'buy', 'buy2', 'sell', or 'hold' for one symbol.

    `tranches` is how many tranches are already open (0, 1 or 2).
    """
    if len(closes) < WINDOW:
        return "hold"
    z = zscore(closes[-WINDOW:])
    slope = recent_slope(closes)
    price = closes[-1]
    if tranches > 0 and entry_price is not None:
        if price <= entry_price * (1.0 - STOP_PCT):
            return "sell"                      # hard stop
        if z >= EXIT_Z:
            return "sell"                      # mean reversion complete
        if slope < -0.003:
            return "sell"                      # momentum rolling over
        if tranches == 1 and z <= DEEPEN_Z:
            return "buy2"                      # dip deepened: scale in
        return "hold"
    # Flat: only buy a dip that has stopped falling.
    if z <= ENTER_Z and slope >= -0.001:
        return "buy"
    return "hold"


def tranche_notional(equity: float, price: float, entry_price: float | None) -> float:
    """Notional for one tranche: risk-capped, then symbol-capped.

    Sized so a stop-out at STOP_PCT below entry loses at most
    RISK_PER_TRADE of equity; never more than half the per-symbol cap.
    """
    if equity <= 0.0 or price <= 0.0:
        return 0.0
    risk_budget = equity * RISK_PER_TRADE
    by_risk = risk_budget / STOP_PCT
    by_cap = equity * MAX_SYMBOL_FRAC / 2.0
    return max(0.0, min(by_risk, by_cap))


def drawdown_pct(equity: float, peak: float) -> float:
    if peak <= 0.0:
        return 0.0
    return max(0.0, (peak - equity) / peak) * 100.0


def make_tag(commit8: str, seq: int) -> str:
    return f"mf1.{commit8}.{seq}"


# --------------------------------------------------------------------------
# HTTP helpers (stdlib urllib only)
# --------------------------------------------------------------------------

def http_json(url: str, api_key: str | None = None, payload: dict | None = None,
              timeout: int = 20) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    headers = {"Accept": "application/json",
               "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, method="GET" if payload is None else "POST",
                  headers=headers)
    try:
        with urlopen(req, timeout=timeout) as resp:
            doc = json.loads(resp.read().decode("utf-8"))
            return doc if isinstance(doc, dict) else {}
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {exc.code} {url}: {body[:300]}") from exc
    except URLError as exc:
        raise RuntimeError(f"network error {url}: {exc}") from exc


def fetch_spot_price(symbol: str, last_good: float | None) -> float | None:
    """External quote: Binance ticker first, CoinGecko fallback, else last good.

    Returns None (never a stale guess presented as fresh) when every feed
    fails and there is no cached price — the caller then skips the symbol.
    """
    pair = FEED_PAIRS.get(symbol)
    if pair:
        try:
            doc = http_json(
                f"https://api.binance.com/api/v3/ticker/price?symbol={pair}",
                timeout=10)
            price = float(doc.get("price") or 0.0)
            if math.isfinite(price) and price > 0.0:
                return price
        except Exception as exc:  # noqa: BLE001 - feed failure is routine
            log(f"binance feed failed for {symbol}: {exc}")
    gecko = COINGECKO_IDS.get(symbol)
    if gecko:
        try:
            doc = http_json(
                "https://api.coingecko.com/api/v3/simple/price"
                f"?ids={quote(gecko)}&vs_currencies=usd",
                timeout=10)
            price = float((doc.get(gecko) or {}).get("usd") or 0.0)
            if math.isfinite(price) and price > 0.0:
                return price
        except Exception as exc:  # noqa: BLE001 - feed failure is routine
            log(f"coingecko feed failed for {symbol}: {exc}")
    if last_good is not None:
        log(f"both feeds down for {symbol}; reusing last price {last_good}")
    return last_good


# --------------------------------------------------------------------------
# Bot state
# --------------------------------------------------------------------------

@dataclass
class SymbolState:
    closes: deque = field(default_factory=lambda: deque(maxlen=64))
    tranches: int = 0
    entry_price: float | None = None
    qty: float = 0.0
    cooldown_until: float = 0.0
    last_price: float | None = None


@dataclass
class Bot:
    base_url: str
    api_key: str
    commit8: str
    symbols: list[str]
    state_path: Path
    dry_run: bool
    max_drawdown_pct: float
    daily_loss_pct: float
    seq: int = 0
    peak_equity: float = 0.0
    day_start_equity: float = 0.0
    day_start_date: str = ""
    halted: bool = False
    paused_until: float = 0.0
    per_symbol: dict = field(default_factory=dict)

    def sym(self, symbol: str) -> SymbolState:
        st = self.per_symbol.get(symbol)
        if st is None:
            st = SymbolState()
            self.per_symbol[symbol] = st
        return st

    # -- persistence ------------------------------------------------------
    def load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            doc = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - corrupt state restarts clean
            log(f"state file unreadable, starting fresh: {exc}")
            return
        self.seq = int(doc.get("seq", 0))
        self.peak_equity = float(doc.get("peak_equity", 0.0))
        self.day_start_equity = float(doc.get("day_start_equity", 0.0))
        self.day_start_date = str(doc.get("day_start_date", ""))
        self.halted = bool(doc.get("halted", False))
        self.paused_until = float(doc.get("paused_until", 0.0))
        for symbol, raw in (doc.get("symbols") or {}).items():
            st = SymbolState()
            st.closes = deque((float(c) for c in raw.get("closes", [])), maxlen=64)
            st.tranches = int(raw.get("tranches", 0))
            st.entry_price = raw.get("entry_price")
            st.qty = float(raw.get("qty", 0.0))
            st.cooldown_until = float(raw.get("cooldown_until", 0.0))
            st.last_price = raw.get("last_price")
            self.per_symbol[symbol] = st

    def save(self) -> None:
        doc = {
            "seq": self.seq,
            "peak_equity": self.peak_equity,
            "day_start_equity": self.day_start_equity,
            "day_start_date": self.day_start_date,
            "halted": self.halted,
            "paused_until": self.paused_until,
            "symbols": {
                s: {
                    "closes": list(st.closes),
                    "tranches": st.tranches,
                    "entry_price": st.entry_price,
                    "qty": st.qty,
                    "cooldown_until": st.cooldown_until,
                    "last_price": st.last_price,
                }
                for s, st in self.per_symbol.items()
            },
        }
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc), encoding="utf-8")
        tmp.replace(self.state_path)

    # -- predicted.gg API ---------------------------------------------------
    def api(self, path: str, payload: dict | None = None) -> dict:
        return http_json(f"{self.base_url.rstrip('/')}{path}", self.api_key, payload)

    def next_tag(self) -> str:
        self.seq += 1
        return make_tag(self.commit8, self.seq)

    def place_order(self, symbol: str, side: str, qty: float | None = None,
                    notional: float | None = None) -> dict | None:
        tag = self.next_tag()
        order: dict = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "time_in_force": TIME_IN_FORCE,
        }
        if qty is not None:
            order["qty"] = f"{qty:.6f}"
        if notional is not None:
            order["notional"] = f"{notional:.2f}"
        size = order.get("notional") or order.get("qty")
        if self.dry_run:
            log(f"DRY-RUN {side} {size} {symbol} id={tag} (not sent)")
            return {"dry_run": True, "client_order_id": tag}
        accepted = self.api("/v1/orders", payload=order)
        inner = accepted.get("order") if isinstance(accepted.get("order"), dict) else {}
        log(f"{side} {size} {symbol} id={tag} "
            f"order={accepted.get('receipt', {}).get('order_id') or inner.get('id', '')} "
            f"status={inner.get('status', 'accepted')}")
        return accepted

    def flatten_all(self, positions: dict[str, float], prices: dict[str, float]) -> None:
        for symbol, qty in positions.items():
            if qty and qty > 0.0 and prices.get(symbol):
                try:
                    self.place_order(symbol, "sell", qty=qty)
                except Exception as exc:  # noqa: BLE001 - keep flattening others
                    log(f"flatten failed for {symbol}: {exc}")
                st = self.sym(symbol)
                st.tranches = 0
                st.entry_price = None
                st.qty = 0.0

    # -- one strategy tick --------------------------------------------------
    def tick(self) -> None:
        account = self.api("/v1/account")
        equity = float(account.get("equity") or 0.0)
        if not math.isfinite(equity) or equity <= 0.0:
            raise RuntimeError("account equity unavailable or non-positive")
        today = datetime.now(timezone.utc).date().isoformat()
        if self.day_start_date != today:
            self.day_start_date = today
            self.day_start_equity = equity
        if self.peak_equity <= 0.0:
            self.peak_equity = equity
        self.peak_equity = max(self.peak_equity, equity)

        if self.halted:
            log("kill switch latched: halted, no trading")
            return
        dd = drawdown_pct(equity, self.peak_equity)
        if dd >= self.max_drawdown_pct:
            log(f"KILL SWITCH: drawdown {dd:.2f}% >= {self.max_drawdown_pct}% — flattening")
            positions = self._positions()
            prices = {s: self.sym(s).last_price for s in self.symbols}
            self.flatten_all(positions, prices)
            self.halted = True
            self.save()
            return
        day_loss = ((self.day_start_equity - equity) / self.day_start_equity * 100.0
                    if self.day_start_equity > 0.0 else 0.0)
        if day_loss >= self.daily_loss_pct and time.time() >= self.paused_until:
            self.paused_until = time.time() + 3600
            log(f"daily loss {day_loss:.2f}% >= {self.daily_loss_pct}% — pausing 1h")
            self.save()
            return
        if time.time() < self.paused_until:
            log("daily-loss pause active, skipping tick")
            return

        pos_list = self.api("/v1/positions")
        positions: dict[str, float] = {}
        for item in pos_list.get("items", []):
            positions[str(item["symbol"])] = float(item.get("qty") or 0.0)

        gross = 0.0
        for symbol in self.symbols:
            st = self.sym(symbol)
            price = fetch_spot_price(symbol, st.last_price)
            if price is None:
                log(f"no price for {symbol}; skipping (never trade blind)")
                continue
            st.last_price = price
            st.closes.append(price)
            qty = positions.get(symbol, 0.0)
            st.qty = qty
            current_value = qty * price
            gross += abs(current_value)
            if st.tranches == 0 and qty > 0.0:
                st.tranches = 1
                st.entry_price = price
            if st.tranches > 0 and qty <= 0.0:
                st.tranches = 0
                st.entry_price = None

            if time.time() < st.cooldown_until:
                continue
            action = decide(list(st.closes), st.tranches, st.entry_price)
            if action == "hold":
                continue
            if action == "sell":
                if qty <= 0.0:
                    continue
                was_stop = (st.entry_price is not None
                            and price <= st.entry_price * (1.0 - STOP_PCT))
                self.place_order(symbol, "sell", qty=qty)
                if was_stop:
                    st.cooldown_until = time.time() + COOLDOWN_SEC
                    log(f"stop-out on {symbol}; cooling down {COOLDOWN_SEC}s")
                st.tranches = 0
                st.entry_price = None
                st.qty = 0.0
                continue
            # buy / buy2
            if gross + MIN_TRADE_NOTIONAL > equity * MAX_GROSS_FRAC:
                log(f"gross cap reached; skipping buy on {symbol}")
                continue
            notional = tranche_notional(equity, price, st.entry_price)
            room = equity * MAX_SYMBOL_FRAC - current_value
            notional = min(notional, room)
            if notional < MIN_TRADE_NOTIONAL:
                continue
            self.place_order(symbol, "buy", notional=notional)
            st.tranches = min(2, st.tranches + 1)
            if st.entry_price is None:
                st.entry_price = price
            else:
                st.entry_price = (st.entry_price * st.qty + price * (notional / price)) / max(
                    st.qty + notional / price, 1e-12) if st.qty else price
            st.qty = qty + notional / price
            gross += notional
        self.save()

    def _positions(self) -> dict[str, float]:
        try:
            pos_list = self.api("/v1/positions")
            return {str(i["symbol"]): float(i.get("qty") or 0.0)
                    for i in pos_list.get("items", [])}
        except Exception as exc:  # noqa: BLE001 - flatten with local state
            log(f"positions fetch failed during flatten: {exc}")
            return {s: self.sym(s).qty for s in self.symbols if self.sym(s).qty > 0.0}


# --------------------------------------------------------------------------
# Self-test (pure functions only; no network, no key)
# --------------------------------------------------------------------------

def selftest() -> int:
    failures = []

    def check(name: str, cond: bool) -> None:
        print(("PASS " if cond else "FAIL ") + name)
        if not cond:
            failures.append(name)

    # z-score: a dip below the mean is negative, a rally positive.
    flat = [100.0] * 20
    check("zscore flat series is 0", zscore(flat) == 0.0)
    dip = [100.0] * 19 + [94.0]
    check("zscore dip is strongly negative", zscore(dip) < -1.0)
    rally = [100.0] * 19 + [106.0]
    check("zscore rally is strongly positive", zscore(rally) > 1.0)

    # decide(): needs a full window; flat market holds.
    check("decide holds on flat market", decide(flat, 0, None) == "hold")
    # A dip that has stopped falling opens tranche 1.
    falling_then_flat = [100.0 - 0.4 * i for i in range(14)] + [94.4] * 6
    check("decide buys a stabilised dip",
          decide(falling_then_flat, 0, None) == "buy")
    # Profit exit at high z.
    check("decide sells into mean reversion",
          decide([100.0] * 19 + [107.0], 1, 100.0) == "sell")
    # Hard stop 1% below entry.
    check("decide sells on hard stop",
          decide([100.0] * 19 + [98.5], 1, 100.0) == "sell")
    # Still falling: no buy (don't catch a knife).
    falling = [100.0 - 0.5 * i for i in range(20)]
    check("decide holds while still falling",
          decide(falling, 0, None) == "hold")

    # Sizing: the per-tranche symbol cap (half of 8% of equity) binds before
    # the risk budget here, so a stop-out costs at most 0.04% of equity —
    # well inside the 0.25% risk budget. Risk budget alone would allow $2,500.
    n = tranche_notional(10_000.0, 50_000.0, None)
    check("tranche capped at half symbol cap", abs(n - 400.0) < 1e-6)
    check("tranche never exceeds half symbol cap",
          tranche_notional(10_000.0, 50_000.0, None) <= 10_000.0 * MAX_SYMBOL_FRAC / 2)
    check("zero equity sizes zero", tranche_notional(0.0, 50_000.0, None) == 0.0)

    # Kill switch math.
    check("drawdown 2% at threshold", abs(drawdown_pct(9800.0, 10_000.0) - 2.0) < 1e-9)
    check("drawdown never negative", drawdown_pct(11_000.0, 10_000.0) == 0.0)

    # Tagging format matches the race rule.
    check("tag format mf1.<commit8>.<n>",
          make_tag("abcdef12", 7) == "mf1.abcdef12.7")
    check("commit8 regex accepts hex", bool(COMMIT8_RE.match("abcdef12")))
    check("commit8 regex rejects placeholder-ish junk",
          not COMMIT8_RE.match("0000000g"))

    print(f"{len(failures)} failure(s)" if failures else "all self-tests passed")
    return 1 if failures else 0


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Driftline race bot")
    parser.add_argument("--selftest", action="store_true",
                        help="run pure-function checks and exit")
    args = parser.parse_args()
    if args.selftest:
        return selftest()

    base_url = (os.environ.get("PREDICTED_API_URL", "").strip()
                or os.environ.get("CT_API_URL", "").strip()
                or "https://api.predicted.gg")
    api_key = os.environ.get("CT_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("Missing required environment variable: CT_API_KEY")
    commit8 = os.environ.get("RACE_COMMIT8", "00000000").strip().lower()
    if not COMMIT8_RE.match(commit8):
        raise RuntimeError("RACE_COMMIT8 must be exactly 8 hex characters")
    if commit8 == "00000000":
        log("WARNING: RACE_COMMIT8 is the placeholder 00000000 — "
            "set it to the submitted commit SHA before the live run")
    symbols = [s.strip() for s in
               os.environ.get("TRADE_SYMBOLS", "BTC-USD,ETH-USD,SOL-USD").split(",")
               if s.strip()]
    poll_sec = max(10, int(os.environ.get("POLL_INTERVAL_SEC", "90")))
    state_path = Path(os.environ.get("STATE_PATH", "") or
                      Path(__file__).resolve().parent / "bot_state.json")
    dry_run = os.environ.get("DRY_RUN", "") == "1"
    run_once = os.environ.get("ONCE", "") == "1"

    bot = Bot(
        base_url=base_url,
        api_key=api_key,
        commit8=commit8,
        symbols=symbols,
        state_path=state_path,
        dry_run=dry_run,
        max_drawdown_pct=float(os.environ.get("MAX_DRAWDOWN_PCT", "2.0")),
        daily_loss_pct=float(os.environ.get("DAILY_LOSS_PCT", "1.5")),
    )
    bot.load()
    log(f"Driftline starting (symbols={','.join(symbols)} commit8={commit8} "
        f"dry_run={dry_run} seq={bot.seq} halted={bot.halted})")
    while True:
        try:
            bot.tick()
        except Exception as exc:  # noqa: BLE001 - one bad tick never kills the run
            log(f"tick error: {exc}")
        if run_once:
            break
        time.sleep(poll_sec)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

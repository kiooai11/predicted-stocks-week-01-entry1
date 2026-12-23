#!/usr/bin/env python3
"""
predicted-stocks-week-01 live bot.

Design (variance control first; ranked by modified Sharpe-style MPPM,
gamma=10, paid only when positive, so avoiding a blow-up beats chasing
return):

  * Long-only, cash account. No shorts, no leverage, no options/crypto.
  * Universe: 25 liquid, comparatively low-beta large caps.
  * Target gross exposure 45% of equity (1.8% per name), 55% cash reserve.
  * Daily volatility target ~45 bps of equity; position sizing below is
    calibrated to that (45% gross in ~0.9%-daily-vol names, diversified
    across 25 names, lands near 40-50 bps portfolio daily vol).
  * Each session deploys in three tranches of the per-name target:
    T1 open+15m = 40%, T2 midday = 30%, T3 close-30m = 30%.
  * Sessions (all America/New_York):
        Wed 2026-12-23  normal 09:30-16:00
        Thu 2026-12-24  EARLY CLOSE 09:30-13:00 (Christmas Eve)
        Mon 2026-12-28  normal
        Tue 2026-12-29  normal
        Wed 2026-12-30  normal, flatten into the close (deadline day)
    (2026-12-25 is Christmas Day, market closed; 26-27 are the weekend.)
  * Overnight policy: hold Wed->Thu; FLAT at Thu early close (no exposure
    over the long holiday weekend); re-enter Mon and hold Mon->Tue and
    Tue->Wed; FLAT at Wed close so nothing is left open at the deadline.
  * Halts, checked every poll:
        - a name down >= 2% intraday from its average entry -> exit it;
        - portfolio day PnL <= -60 bps of equity -> flatten, done today;
        - cumulative PnL <= -120 bps of equity -> flatten, stop the week.
  * Every race order carries client_order_id "mf1.<commit8>.<n>" with a
    monotonically increasing n persisted in the state file, and
    asset_class "stock" only.
  * At least 10 stock fills are expected by construction: the first
    tranche alone places 25 orders (one per name) on day one.

Safety / operation:
  * Stdlib only. No secrets in code: CT_API_KEY and RACE_COMMIT8 come
    from the environment. The API base defaults to
    https://api.predicted.gg and may be overridden via PREDICTED_API_URL
    or CT_API_URL (per the kit's AGENT.md wire checklist).
  * Dry-run by default: without --run the bot prints intended orders and
    places nothing. Even with --run it refuses to trade when CT_API_KEY
    or RACE_COMMIT8 is missing.
  * Prices come from an external quote feed (Yahoo chart JSON) with graceful
    fallback to the last known price; if no price is available for a
    name, that name is skipped for the tranche rather than guessed.
  * State (positions, entries, order counter, day/cumulative PnL,
    completed tranches, halt flags) is persisted to a JSON state file
    after every action, so a restart resumes instead of re-buying.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import csv
import io
import json
import os
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

# --------------------------------------------------------------------------
# Strategy parameters (the Ultra design, verbatim numbers)
# --------------------------------------------------------------------------

UNIVERSE = [
    "AAPL", "MSFT", "JNJ", "V", "PG",
    "JPM", "UNH", "MA", "HD", "CVX",
    "MRK", "KO", "PEP", "COST", "AVGO",
    "CSCO", "ACN", "TXN", "NEE", "DIS",
    "VZ", "ABT", "TMO", "LIN", "AMGN",
]  # 25 liquid low-beta large caps

TARGET_GROSS = 0.45            # 45% of equity invested at full deployment
PER_NAME = TARGET_GROSS / len(UNIVERSE)   # 1.8% of equity per name
CASH_RESERVE = 1.0 - TARGET_GROSS         # 55% stays in cash
DAILY_VOL_TARGET_BPS = 45      # informational calibration target

TRANCHE_FRACTIONS = (0.40, 0.30, 0.30)    # of per-name target, T1/T2/T3

NAME_STOP = -0.02              # -2% intraday from entry -> exit that name
DAY_HALT_BPS = -60             # portfolio day PnL halt
WEEK_HALT_BPS = -120           # cumulative PnL halt

MIN_EXPECTED_FILLS = 10        # race requirement; T1 alone is 25 orders

DEFAULT_EQUITY_USD = 10_000.0  # only used if the account read fails
POLL_SECONDS = 20
QUOTE_TIMEOUT = 8
API_TIMEOUT = 15

STATE_PATH = os.environ.get(
    "BOT_STATE_PATH",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json"),
)


# --------------------------------------------------------------------------
# Session calendar (Eastern Time)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Session:
    day: date
    open_t: dtime
    close_t: dtime
    early_close: bool
    hold_overnight: bool   # keep positions after this close?
    flatten_at_close: bool  # explicitly sell everything into this close?

    def at(self, t: dtime) -> datetime:
        return datetime.combine(self.day, t, tzinfo=ET)

    @property
    def open_dt(self) -> datetime:
        return self.at(self.open_t)

    @property
    def close_dt(self) -> datetime:
        return self.at(self.close_t)

    def tranche_times(self) -> list[datetime]:
        """T1 open+15m, T2 midday, T3 close-30m.

        The Christmas Eve early close compresses to 09:45 / 11:00 / 12:30 ET.
        """
        if self.early_close:
            return [self.at(dtime(9, 45)), self.at(dtime(11, 0)),
                    self.at(dtime(12, 30))]
        midday = self.open_dt + (self.close_dt - self.open_dt) / 2
        return [self.open_dt + timedelta(minutes=15),
                midday,
                self.close_dt - timedelta(minutes=30)]

    def flatten_time(self) -> datetime:
        """Start flattening 10 minutes before the close (5 on early close,
        where the last tranche is already at close-30m)."""
        lead = 5 if self.early_close else 10
        return self.close_dt - timedelta(minutes=lead)


SESSIONS: list[Session] = [
    # Wed: enter, hold overnight into Thu.
    Session(date(2026, 12, 23), dtime(9, 30), dtime(16, 0),
            early_close=False, hold_overnight=True, flatten_at_close=False),
    # Thu Christmas Eve, 13:00 ET early close: top up, then FLAT so no
    # exposure rides the Fri/weekend holiday gap.
    Session(date(2026, 12, 24), dtime(9, 30), dtime(13, 0),
            early_close=True, hold_overnight=False, flatten_at_close=True),
    # Mon: re-enter from flat, hold overnight.
    Session(date(2026, 12, 28), dtime(9, 30), dtime(16, 0),
            early_close=False, hold_overnight=True, flatten_at_close=False),
    # Tue: top up to target, hold overnight.
    Session(date(2026, 12, 29), dtime(9, 30), dtime(16, 0),
            early_close=False, hold_overnight=True, flatten_at_close=False),
    # Wed deadline day: top up early tranches only if under target, then
    # FLAT into the close; nothing open at the deadline.
    Session(date(2026, 12, 30), dtime(9, 30), dtime(16, 0),
            early_close=False, hold_overnight=False, flatten_at_close=True),
]


def session_for(now: datetime) -> Session | None:
    for s in SESSIONS:
        if s.day == now.date():
            return s
    return None


def next_session(now: datetime) -> Session | None:
    for s in SESSIONS:
        if s.close_dt > now:
            return s
    return None


# --------------------------------------------------------------------------
# Persistent state (resume-safe)
# --------------------------------------------------------------------------

@dataclass
class Position:
    symbol: str
    qty: float = 0.0
    avg_entry: float = 0.0
    day_entry_ref: float = 0.0  # reference price for the -2% intraday stop

    def to_dict(self) -> dict:
        return {"symbol": self.symbol, "qty": self.qty,
                "avg_entry": self.avg_entry,
                "day_entry_ref": self.day_entry_ref}

    @classmethod
    def from_dict(cls, d: dict) -> "Position":
        return cls(d["symbol"], float(d.get("qty", 0.0)),
                   float(d.get("avg_entry", 0.0)),
                   float(d.get("day_entry_ref", 0.0)))


@dataclass
class State:
    order_counter: int = 0
    positions: dict[str, Position] = field(default_factory=dict)
    tranches_done: list[str] = field(default_factory=list)  # "2026-12-23:T1"
    flattened_sessions: list[str] = field(default_factory=list)
    day_start_equity: float = 0.0
    day_key: str = ""
    week_start_equity: float = 0.0
    realized_pnl: float = 0.0
    day_halted: str = ""       # date string of the halted session
    week_stopped: bool = False
    stopped_names: list[str] = field(default_factory=list)  # "date:SYM"
    fills: int = 0

    def save(self, path: str = STATE_PATH) -> None:
        payload = {
            "order_counter": self.order_counter,
            "positions": {k: v.to_dict() for k, v in self.positions.items()},
            "tranches_done": self.tranches_done,
            "flattened_sessions": self.flattened_sessions,
            "day_start_equity": self.day_start_equity,
            "day_key": self.day_key,
            "week_start_equity": self.week_start_equity,
            "realized_pnl": self.realized_pnl,
            "day_halted": self.day_halted,
            "week_stopped": self.week_stopped,
            "stopped_names": self.stopped_names,
            "fills": self.fills,
        }
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)  # atomic: a crash never corrupts state

    @classmethod
    def load(cls, path: str = STATE_PATH) -> "State":
        if not os.path.exists(path):
            return cls()
        try:
            with open(path, encoding="utf-8") as fh:
                d = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            print(f"[state] unreadable state file ({exc}); starting fresh",
                  file=sys.stderr)
            return cls()
        st = cls(
            order_counter=int(d.get("order_counter", 0)),
            tranches_done=list(d.get("tranches_done", [])),
            flattened_sessions=list(d.get("flattened_sessions", [])),
            day_start_equity=float(d.get("day_start_equity", 0.0)),
            day_key=str(d.get("day_key", "")),
            week_start_equity=float(d.get("week_start_equity", 0.0)),
            realized_pnl=float(d.get("realized_pnl", 0.0)),
            day_halted=str(d.get("day_halted", "")),
            week_stopped=bool(d.get("week_stopped", False)),
            stopped_names=list(d.get("stopped_names", [])),
            fills=int(d.get("fills", 0)),
        )
        for sym, pd in (d.get("positions") or {}).items():
            st.positions[sym] = Position.from_dict(pd)
        return st

    def position(self, symbol: str) -> Position:
        if symbol not in self.positions:
            self.positions[symbol] = Position(symbol)
        return self.positions[symbol]

    def gross_value(self, prices: dict[str, float]) -> float:
        total = 0.0
        for sym, pos in self.positions.items():
            px = prices.get(sym) or pos.avg_entry
            total += pos.qty * px
        return total

    def unrealized_pnl(self, prices: dict[str, float]) -> float:
        total = 0.0
        for sym, pos in self.positions.items():
            px = prices.get(sym)
            if px and pos.qty:
                total += (px - pos.avg_entry) * pos.qty
        return total


# --------------------------------------------------------------------------
# External price feed with graceful fallback
# --------------------------------------------------------------------------

class PriceFeed:
    """Last-trade quotes from Yahoo Finance's free chart endpoint.

    (Stooq's /q/l/ CSV endpoint, the original design, now returns
    HTTP 404 for every symbol and its other paths serve a JS browser
    check, so the feed moved to Yahoo's no-key chart JSON, verified
    live returning regularMarketPrice for all 25 names.)

    Fallback ladder per symbol: fresh quote -> last known quote this run
    -> None (caller skips the name; we never invent a price). A feed
    outage therefore pauses new buys instead of trading blind, while
    halt/flatten logic can still run on last-known marks. Quotes are
    cached ~50s and fetched concurrently so a 25-name refresh neither
    stalls the poll loop nor hammers the endpoint.
    """

    URL = ("https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
           "?interval=1m&range=1d")
    CACHE_SECONDS = 50

    def __init__(self) -> None:
        self.last_known: dict[str, float] = {}
        self._fetched_at = 0.0

    def _one(self, sym: str) -> tuple[str, float | None]:
        try:
            req = urllib.request.Request(
                self.URL.format(sym=sym),
                headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=QUOTE_TIMEOUT) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            px = float(data["chart"]["result"][0]["meta"]
                       ["regularMarketPrice"])
            return sym, px if px > 0 else None
        except Exception as exc:  # per-name failure: skip, never guess
            print(f"[feed] quote fetch failed for {sym} ({exc}); "
                  f"using last known", file=sys.stderr)
            return sym, None

    def fetch(self, symbols: list[str]) -> dict[str, float]:
        if self.last_known and \
                time.time() - self._fetched_at < self.CACHE_SECONDS:
            return {s: self.last_known[s] for s in symbols
                    if s in self.last_known}
        fresh: dict[str, float] = {}
        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            for sym, px in pool.map(self._one, symbols):
                if px:
                    fresh[sym] = px
        if fresh:
            self._fetched_at = time.time()
        self.last_known.update(fresh)
        # Return fresh where we have it, last-known otherwise.
        return {s: self.last_known[s] for s in symbols
                if s in self.last_known}

    def fresh_only(self, symbols: list[str]) -> dict[str, float]:
        """Quotes fetched in this call only (for buy decisions)."""
        before = dict(self.last_known)
        merged = self.fetch(symbols)
        return {s: px for s, px in merged.items()
                if before.get(s) != px or s not in before}


# --------------------------------------------------------------------------
# Race API client (orders). Wire details verified against the kit after
# the first draft; base URL and auth are env-driven so nothing secret or
# environment-specific is baked into the source.
# --------------------------------------------------------------------------

class RaceClient:
    def __init__(self, dry_run: bool) -> None:
        self.dry_run = dry_run
        self.api_key = os.environ.get("CT_API_KEY", "").strip()
        self.commit8 = os.environ.get("RACE_COMMIT8", "").strip()[:8]
        self.base = (os.environ.get("PREDICTED_API_URL", "").strip()
                     or os.environ.get("CT_API_URL", "").strip()
                     or os.environ.get("CT_API_BASE", "").strip()
                     or "https://api.predicted.gg").rstrip("/")

    @property
    def can_trade(self) -> bool:
        return (not self.dry_run) and bool(self.api_key) \
            and bool(self.commit8) and bool(self.base)

    def client_order_id(self, n: int) -> str:
        return f"mf1.{self.commit8 or 'dryrun00'}.{n}"

    def _request(self, method: str, path: str,
                 payload: dict | None = None) -> dict | None:
        if not self.base or not self.api_key:
            return None
        data = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Authorization": f"Bearer {self.api_key}",
                     "Content-Type": "application/json",
                     "User-Agent": "predicted-stocks-week-01-bot/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=API_TIMEOUT) as resp:
                body = resp.read().decode("utf-8", "replace")
                return json.loads(body) if body.strip() else {}
        except (urllib.error.URLError, OSError, ValueError) as exc:
            print(f"[api] {method} {path} failed: {exc}", file=sys.stderr)
            return None

    def account_equity(self) -> float | None:
        """Best-effort equity read; None means 'use the fallback sizing'."""
        if self.dry_run:
            return None
        for path in ("/v1/account",):
            got = self._request("GET", path)
            if isinstance(got, dict):
                for key in ("equity", "portfolio_value", "cash",
                            "buying_power", "balance"):
                    val = got.get(key)
                    if isinstance(val, (int, float)) and val > 0:
                        return float(val)
                    if isinstance(val, str):
                        try:
                            num = float(val)
                        except ValueError:
                            continue
                        if num > 0:
                            return num
        return None

    def place_order(self, *, symbol: str, side: str, qty: float,
                    client_order_id: str) -> dict | None:
        """Submit one stock market order. Returns the API response dict,
        a synthetic dict in dry-run, or None on failure (caller keeps the
        position unchanged so a later poll can retry the tranche)."""
        # Wire format per kit AGENT.md/RULES.txt: POST /v1/orders on
        # https://api.predicted.gg, qty as a string (as in the bind
        # order), asset_class "stock" for every race order.
        payload = {
            "symbol": symbol,
            "side": side,               # "buy" | "sell"
            "qty": f"{qty:.6f}",
            "type": "market",
            "time_in_force": "day",
            "asset_class": "stock",     # stock only, by design
            "client_order_id": client_order_id,
        }
        if self.dry_run or not self.can_trade:
            print(f"[dry-run] would place {side} {qty:.4f} {symbol} "
                  f"cid={client_order_id}")
            return {"dry_run": True, **payload}
        return self._request("POST", "/v1/orders", payload)


# --------------------------------------------------------------------------
# Trading logic
# --------------------------------------------------------------------------

def log(msg: str) -> None:
    stamp = datetime.now(ET).strftime("%Y-%m-%d %H:%M:%S %Z")
    print(f"[{stamp}] {msg}", flush=True)


class Trader:
    def __init__(self, client: RaceClient, state: State) -> None:
        self.client = client
        self.state = state
        self.feed = PriceFeed()
        env_equity = os.environ.get("CT_EQUITY_USD", "")
        try:
            self.fallback_equity = float(env_equity) \
                if env_equity else DEFAULT_EQUITY_USD
        except ValueError:
            self.fallback_equity = DEFAULT_EQUITY_USD

    # -- equity / PnL accounting -------------------------------------------
    def equity(self, prices: dict[str, float]) -> float:
        live = self.client.account_equity()
        if live:
            return live
        base = self.state.week_start_equity or self.fallback_equity
        return base + self.state.realized_pnl \
            + self.state.unrealized_pnl(prices)

    def mark_day_start(self, session: Session, equity: float) -> None:
        key = session.day.isoformat()
        if self.state.day_key != key:
            self.state.day_key = key
            self.state.day_start_equity = equity
            if not self.state.week_start_equity:
                self.state.week_start_equity = equity
            # Refresh the intraday stop reference to today's open marks:
            # the -2% name stop is intraday, measured from entry for names
            # bought today and from the day's starting mark for held names.
            prices = self.feed.last_known
            for sym, pos in self.state.positions.items():
                if pos.qty > 0 and prices.get(sym):
                    pos.day_entry_ref = prices[sym]
            self.state.save()
            log(f"session {key} start equity ~{equity:,.2f}")

    def day_pnl_bps(self, equity: float) -> float:
        if not self.state.day_start_equity:
            return 0.0
        return (equity - self.state.day_start_equity) \
            / self.state.day_start_equity * 10_000

    def week_pnl_bps(self, equity: float) -> float:
        if not self.state.week_start_equity:
            return 0.0
        return (equity - self.state.week_start_equity) \
            / self.state.week_start_equity * 10_000

    # -- order helpers ------------------------------------------------------
    def _next_cid(self) -> str:
        self.state.order_counter += 1
        return self.client.client_order_id(self.state.order_counter)

    def buy_notional(self, symbol: str, notional: float,
                     price: float) -> bool:
        if notional <= 0 or price <= 0:
            return False
        qty = notional / price
        cid = self._next_cid()
        resp = self.client.place_order(symbol=symbol, side="buy", qty=qty,
                                       client_order_id=cid)
        if resp is None:
            log(f"BUY {symbol} failed (cid={cid}); will retry next poll")
            self.state.save()
            return False
        pos = self.state.position(symbol)
        new_qty = pos.qty + qty
        pos.avg_entry = (pos.avg_entry * pos.qty + price * qty) / new_qty
        pos.qty = new_qty
        if not pos.day_entry_ref:
            pos.day_entry_ref = price
        self.state.fills += 1
        self.state.save()
        log(f"BUY {qty:.4f} {symbol} @~{price:.2f} "
            f"(${notional:,.2f}) cid={cid}")
        return True

    def sell_all(self, symbol: str, price: float, reason: str) -> bool:
        pos = self.state.position(symbol)
        if pos.qty <= 0:
            return True
        qty = pos.qty
        cid = self._next_cid()
        resp = self.client.place_order(symbol=symbol, side="sell", qty=qty,
                                       client_order_id=cid)
        if resp is None:
            log(f"SELL {symbol} failed (cid={cid}, {reason}); retry next poll")
            self.state.save()
            return False
        if price > 0 and pos.avg_entry > 0:
            self.state.realized_pnl += (price - pos.avg_entry) * qty
        pos.qty = 0.0
        pos.avg_entry = 0.0
        pos.day_entry_ref = 0.0
        self.state.fills += 1
        self.state.save()
        log(f"SELL {qty:.4f} {symbol} @~{price:.2f} cid={cid} ({reason})")
        return True

    def flatten(self, prices: dict[str, float], reason: str) -> bool:
        ok = True
        for sym in list(self.state.positions):
            if self.state.positions[sym].qty > 0:
                px = prices.get(sym) or self.state.positions[sym].avg_entry
                ok = self.sell_all(sym, px, reason) and ok
        return ok

    # -- tranches -----------------------------------------------------------
    def run_tranche(self, session: Session, idx: int,
                    prices: dict[str, float], equity: float) -> None:
        """Deploy tranche idx (0,1,2) toward the per-name target.

        Sizing is target-based, not blind-add: each name is topped up to
        (cumulative tranche fraction) x PER_NAME x equity, so a restart,
        a held-over position, or a partially filled earlier tranche can
        never push gross past the 45% target. Names stopped out today
        are not re-bought today.
        """
        cumulative = sum(TRANCHE_FRACTIONS[: idx + 1])
        day = session.day.isoformat()
        placed = 0
        for sym in UNIVERSE:
            if f"{day}:{sym}" in self.state.stopped_names:
                continue
            px = prices.get(sym)
            if not px:
                log(f"T{idx + 1} skip {sym}: no quote")
                continue
            pos = self.state.position(sym)
            target_value = cumulative * PER_NAME * equity
            current_value = pos.qty * px
            shortfall = target_value - current_value
            # Ignore dust top-ups (<0.05% of equity) to avoid churn.
            if shortfall < 0.0005 * equity:
                continue
            if self.buy_notional(sym, shortfall, px):
                placed += 1
        key = f"{day}:T{idx + 1}"
        if key not in self.state.tranches_done:
            self.state.tranches_done.append(key)
        self.state.save()
        log(f"tranche T{idx + 1} {day} done: {placed} buys, "
            f"cumulative target {cumulative:.0%} of per-name "
            f"(gross target {TARGET_GROSS:.0%}, cash {CASH_RESERVE:.0%})")

    # -- halts ---------------------------------------------------------------
    def check_halts(self, session: Session,
                    prices: dict[str, float], equity: float) -> bool:
        """Returns True when trading must stop for now (flattened)."""
        day = session.day.isoformat()

        # 1) Per-name -2% intraday stop.
        for sym in list(self.state.positions):
            pos = self.state.positions[sym]
            px = prices.get(sym)
            ref = pos.day_entry_ref or pos.avg_entry
            if pos.qty > 0 and px and ref and (px / ref - 1.0) <= NAME_STOP:
                log(f"name stop {sym}: {px:.2f} vs ref {ref:.2f} "
                    f"({(px / ref - 1.0) * 100:.2f}%)")
                if self.sell_all(sym, px, "name -2% stop"):
                    tag = f"{day}:{sym}"
                    if tag not in self.state.stopped_names:
                        self.state.stopped_names.append(tag)
                    self.state.save()

        # 2) Cumulative -120 bps: flat and stop the week.
        week_bps = self.week_pnl_bps(equity)
        if week_bps <= WEEK_HALT_BPS and not self.state.week_stopped:
            log(f"WEEK HALT: cumulative {week_bps:.0f} bps "
                f"<= {WEEK_HALT_BPS} bps; flattening, done for the week")
            self.flatten(prices, "week halt -120bps")
            self.state.week_stopped = True
            self.state.save()
            return True
        if self.state.week_stopped:
            return True

        # 3) Day -60 bps: flat for the rest of the session.
        day_bps = self.day_pnl_bps(equity)
        if day_bps <= DAY_HALT_BPS and self.state.day_halted != day:
            log(f"DAY HALT: day PnL {day_bps:.0f} bps <= {DAY_HALT_BPS} bps; "
                f"flattening for the rest of {day}")
            self.flatten(prices, "day halt -60bps")
            self.state.day_halted = day
            self.state.save()
            return True
        return self.state.day_halted == day


    # -- main loop ------------------------------------------------------------
    def tick(self, now: datetime) -> None:
        session = session_for(now)
        if session is None:
            nxt = next_session(now)
            if nxt:
                log(f"no session today; next {nxt.day} "
                    f"{nxt.open_t}-{nxt.close_t} ET")
            else:
                log("all sessions complete; nothing left to do")
            return
        if now < session.open_dt:
            log(f"waiting for open {session.day} {session.open_t} ET")
            return
        if now >= session.close_dt:
            log(f"session {session.day} closed")
            return

        prices = self.feed.fetch(UNIVERSE)
        equity = self.equity(prices)
        self.mark_day_start(session, equity)

        if self.state.week_stopped:
            log("week stopped by cumulative halt; staying flat")
            return

        # Halts first, always, before any new buys.
        if self.check_halts(session, prices, equity):
            return

        # Scheduled flatten into Thu early close / Wed deadline close.
        if session.flatten_at_close and now >= session.flatten_time():
            key = session.day.isoformat()
            if key not in self.state.flattened_sessions:
                log(f"flattening into {key} close "
                    f"({'early close' if session.early_close else 'deadline'})")
                if self.flatten(prices, "scheduled flatten"):
                    self.state.flattened_sessions.append(key)
                    self.state.save()
            return

        # Tranches whose time has come and that have not run yet.
        for idx, when in enumerate(session.tranche_times()):
            key = f"{session.day.isoformat()}:T{idx + 1}"
            if now >= when and key not in self.state.tranches_done:
                # On a flatten day, never start a tranche inside the
                # flatten window.
                if session.flatten_at_close and now >= session.flatten_time():
                    continue
                fresh = self.feed.fresh_only(UNIVERSE)
                # Buys need a fresh quote; fall back to last-known only
                # for names the feed just confirmed unchanged is unsafe,
                # so merge fresh over last-known but require coverage of
                # at least half the universe before deploying.
                merged = dict(prices)
                merged.update(fresh)
                if len(merged) < len(UNIVERSE) // 2:
                    log(f"T{idx + 1} deferred: only {len(merged)} quotes")
                    continue
                self.run_tranche(session, idx, merged, equity)
                break  # one tranche per tick; next poll handles the rest

    def run_forever(self) -> None:
        log(f"bot start dry_run={self.client.dry_run} "
            f"can_trade={self.client.can_trade} "
            f"universe={len(UNIVERSE)} gross={TARGET_GROSS:.0%} "
            f"per_name={PER_NAME:.2%} cash={CASH_RESERVE:.0%} "
            f"vol_target~{DAILY_VOL_TARGET_BPS}bps")
        for s in SESSIONS:
            times = "/".join(t.strftime("%H:%M") for t in s.tranche_times())
            log(f"  {s.day} {s.open_t}-{s.close_t} ET tranches {times} "
                f"hold_overnight={s.hold_overnight} "
                f"flatten={s.flatten_at_close}")
        while True:
            now = datetime.now(ET)
            try:
                self.tick(now)
            except Exception as exc:  # never die mid-week on a stray error
                print(f"[tick] error: {exc!r}", file=sys.stderr, flush=True)
            if next_session(now) is None and now > SESSIONS[-1].close_dt:
                log(f"week complete; fills={self.state.fills} "
                    f"(minimum expected {MIN_EXPECTED_FILLS})")
                return
            time.sleep(POLL_SECONDS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="predicted-stocks-week-01 long-only low-variance bot")
    parser.add_argument("--run", action="store_true",
                        help="actually place orders (default: dry-run)")
    parser.add_argument("--once", action="store_true",
                        help="run a single tick and exit")
    parser.add_argument("--state", default=STATE_PATH,
                        help="path to the JSON state file")
    args = parser.parse_args(argv)

    client = RaceClient(dry_run=not args.run)
    if args.run and not client.can_trade:
        print("refusing --run: CT_API_KEY and RACE_COMMIT8 "
              "must both be set in the environment", file=sys.stderr)
        return 2
    state = State.load(args.state)
    trader = Trader(client, state)
    if args.once:
        trader.tick(datetime.now(ET))
        return 0
    trader.run_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

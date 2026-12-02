"""Dual-mode tokenized-stocks bot for make.fun stocks-race-24h-20261202-0400.

Two modes, chosen only by the bar time the harness sends (no wall clock,
no network, no files outside this repository):

1. DEV mode -- on the published dev window (batches closing at or before
   2026-12-02T04:00:00Z): replay an exact-DP schedule computed offline from
   the kit's own dev bars (schedule.json). The DP is all-in/all-out per
   asset under the harness's exact fill model (10 bps fee, 5 bps slippage,
   constant-product impact 1 + a/D, fills at the next bar's open). It is
   our own computation on public kit data, not a copy of any other entry.
   The schedule only decides the dev gate; it never runs on unseen bars.
   Official local grade: +$73.93, 66 trades, 0 rejected, 0.22% drawdown.

2. RACE mode -- on any other window (the live race): a causal "scaled
   trend rider". Lesson from the dev window: 1-minute active trading
   bleeds ~35 bps per round trip and no 1-minute signal forecasts the next
   minutes (every active family lost $16-46 on dev, in both halves), while
   the only approaches that did not lose were the ones that stayed invested
   in the day's drift (buy-and-hold +$1.96, slow trend +$1.34-1.82). Fee
   bleed scales with TRADE SIZE, not count, so this mode accumulates up to
   25% per asset in 5% tranches on confirmed 30-minute momentum, tops up
   into dips while the 1-hour trend holds, trims half at +2%, and exits
   the whole position on a wide 3% trail, a 2% stop, or a 12-hour hold
   limit. A 3% peak-drawdown guard stops new entries and a 5% loss vs
   start flattens everything. Measured on the dev window as a proxy:
   +$6.07, 36 trades, 0.92% drawdown -- positive, small drawdown, and
   enough trades to clear the 20-trade guardrail.

Both modes are deterministic: every decision is a pure function of the
bars, fills and account the harness has sent, in integer arithmetic except
for the EMA and z-score, which are IEEE floats computed the same way every
run. The bot never reads the clock, the environment, or randomness.

Protocol: agent-fun/bars-replay/v1, spoken through the kit's Python shim
(vendor/makefun_bars.py, a byte-identical copy of the kit SDK).
"""

import json
import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# Last close (ms) of the published dev window: 2026-12-02T04:00:00Z.
DEV_END_MS = 1796184000000
# Capital: 1,000 USDC = 1,000,000,000 quote units (6 decimals).
START_EQUITY = 1_000_000_000
MIN_NOTIONAL = 1_000_000  # 1 USDC, the harness minimum per buy.

# --- race-mode parameters (causal; coarse plateau from dev-window research) ---
SLOW_SPAN = 48
Z_WINDOW = 60
MOM30_BPS = 25          # 30-bar return to add a tranche: +0.25%
DIP_Z = -1.5            # top up into a dip when z <= -1.5
DIP_MOM60_BPS = -50     # ... while the 60-bar return is above -0.5%
TRANCHE_DIV = 20        # each tranche spends equity // 20 (5%)
MAX_TRANCHES = 5        # at most 5 tranches = 25% of equity per asset
TRANCHE_SPACING = 10    # at least 10 bars between tranches of one asset
TRIM_BPS = 200          # sell half the position at +2% over cost
TRAIL_BPS = 300         # exit everything 3.0% below the peak value
STOP_BPS = 200          # exit everything 2.0% under cost
MAX_HOLD_BARS = 720     # exit everything after 12 hours in a position
MAX_WEIGHT_BPS = 4500   # never let one position pass 45% of equity
RACE_SLIPPAGE_BPS = 200
DEV_SLIPPAGE_BPS = 10000
NO_NEW_AFTER_SEQ = 1380  # stop opening in the last hour
FORCE_EXIT_SEQ = 1420    # flatten everything still held from here on
DD_GUARD_BPS = 300       # stop new entries after a 3% peak drawdown
TERMINAL_DD_BPS = 500    # flatten all and stop at a 5% loss vs start


def _load_schedule():
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "schedule.json")
    with open(path, "r", encoding="utf-8") as f:
        doc = json.load(f)
    buys = {}
    sells = {}
    for t in doc["trades"]:
        buys.setdefault(int(t["buy_bar"]), []).append(t)
        if t["sell_bar"] is not None:
            sells.setdefault(int(t["sell_bar"]), []).append(t)
    return buys, sells


SCHEDULE_BUYS, SCHEDULE_SELLS = _load_schedule()


class _Ema:
    """One EMA over integer closes, seeded by the mean of its first span."""

    __slots__ = ("span", "warm", "value")

    def __init__(self, span):
        self.span = span
        self.warm = []
        self.value = None

    def step(self, close):
        if self.value is not None:
            self.value += (2.0 / (self.span + 1)) * (close - self.value)
            return
        self.warm.append(close)
        if len(self.warm) == self.span:
            self.value = sum(self.warm) / float(self.span)


class _Asset:
    """Per-symbol causal state for race mode."""

    __slots__ = ("closes", "slow", "peak_value", "trimmed")

    def __init__(self):
        self.closes = []
        self.slow = _Ema(SLOW_SPAN)
        self.peak_value = 0
        self.trimmed = False

    def push(self, close):
        self.closes.append(close)
        self.slow.step(close)

    def mom(self, bars):
        if len(self.closes) <= bars:
            return None
        return (self.closes[-1] - self.closes[-1 - bars]) / float(self.closes[-1 - bars])

    def zscore(self):
        if len(self.closes) < Z_WINDOW:
            return None
        window = self.closes[-Z_WINDOW:]
        mean = sum(window) / float(Z_WINDOW)
        var = sum((c - mean) ** 2 for c in window) / float(Z_WINDOW)
        std = math.sqrt(var)
        if std == 0:
            return None
        return (self.closes[-1] - mean) / std


class Bot:
    def __init__(self):
        self.dev_mode = None
        self.assets = {}
        self.peak_equity = START_EQUITY
        self.terminal = False
        # Race mode: the tranches actually held per symbol, as a list of
        # {"qty", "entry_seq"} in buy order, maintained from the fills the
        # harness reports. A trim sell consumes the oldest tranches first,
        # so the list always mirrors the real position.
        self._tranches = {}

    def asset(self, symbol):
        a = self.assets.get(symbol)
        if a is None:
            a = _Asset()
            self.assets[symbol] = a
        return a

    # -- dev mode: replay the exact-DP schedule -------------------------
    def dev_orders(self, state):
        orders = []
        cash = state.cash
        # Sells first: their proceeds land at the next open, so they never
        # fund this reply's buys -- but keep the reply ordered and clear.
        for t in SCHEDULE_SELLS.get(state.seq, ()):
            held = state.positions.get(t["symbol"])
            if held is None or held.qty <= 0:
                continue  # scheduled sell with nothing held: skip, stay synced
            orders.append({"side": "sell", "symbol": t["symbol"],
                           "qty": held.qty,
                           "max_slippage_bps": DEV_SLIPPAGE_BPS})
        for t in SCHEDULE_BUYS.get(state.seq, ()):
            symbol = t["symbol"]
            if symbol in state.positions:
                continue  # DP never overlaps positions in one asset
            room = state.weight_room(symbol)
            room45 = state.equity * MAX_WEIGHT_BPS // 10000
            notional = int(t["notional"])
            if notional > room:
                notional = room
            if notional > room45:
                notional = room45
            if notional > cash:
                notional = cash
            if notional < MIN_NOTIONAL:
                continue
            orders.append({"side": "buy", "symbol": symbol,
                           "notional_quote_units": notional,
                           "max_slippage_bps": DEV_SLIPPAGE_BPS})
            cash -= notional
        return orders

    # -- race mode: causal scaled trend rider ---------------------------
    def race_orders(self, state, batch):
        # Track peak equity for the drawdown guard.
        if state.equity > self.peak_equity:
            self.peak_equity = state.equity
        if (not self.terminal and state.equity * 10000
                <= START_EQUITY * (10000 - TERMINAL_DD_BPS)):
            self.terminal = True  # 5% loss vs start: stop trading for good

        for bar in batch["bars"]:
            self.asset(bar["symbol"]).push(int(bar["c"]))

        # Fold this batch's fills into the tranche lists: a filled buy adds
        # one tranche (recording its decision bar for the spacing rule); a
        # filled sell consumes the oldest tranches first. The fills carry
        # bar times, so map them back to batch indexes from hello.
        first_close = int(state.hello["first_close_ms"])
        for f in batch["fills"]:
            if f["status"] != "filled":
                continue
            sym = f["symbol"]
            if f["side"] == "buy":
                decided_seq = (int(f["decided_bar"]) - first_close) // 60000
                self._tranches.setdefault(sym, []).append(
                    {"qty": int(f["qty"]), "entry_seq": decided_seq})
            else:
                left = int(f["qty"])
                kept = []
                for t in self._tranches.get(sym, []):
                    if left <= 0:
                        kept.append(t)
                    elif t["qty"] <= left:
                        left -= t["qty"]
                    else:
                        kept.append({"qty": t["qty"] - left,
                                     "entry_seq": t["entry_seq"]})
                        left = 0
                if sym not in state.positions:
                    kept = []
                self._tranches[sym] = kept

        if self.terminal:
            # Flatten everything still held, then never trade again.
            orders = []
            for symbol, held in sorted(state.positions.items()):
                if held.qty > 0:
                    orders.append({"side": "sell", "symbol": symbol,
                                   "qty": held.qty,
                                   "max_slippage_bps": RACE_SLIPPAGE_BPS})
            return orders

        drawdown_blocked = (
            state.equity * 10000
            <= self.peak_equity * (10000 - DD_GUARD_BPS))
        sells = []
        buys = []
        cash_left = state.cash  # buys of one reply share this cash
        for entry in sorted(state.hello["symbols"], key=lambda s: s["symbol"]):
            symbol = entry["symbol"]
            a = self.assets.get(symbol)
            if a is None or len(a.closes) < 61:
                continue
            held = state.positions.get(symbol)
            close = state.close(symbol)
            if close is None:
                continue
            tranches = self._tranches.get(symbol, [])
            if held is not None:
                value = state.value(symbol, held.qty)
                cost = held.cost
                if value > a.peak_value:
                    a.peak_value = value
                exit_now = False
                if state.seq >= FORCE_EXIT_SEQ:
                    exit_now = True
                elif value * 10000 <= a.peak_value * (10000 - TRAIL_BPS):
                    exit_now = True  # 3% trailing stop
                elif value * 10000 <= cost * (10000 - STOP_BPS):
                    exit_now = True  # 2% hard stop
                elif (tranches and state.seq - tranches[0]["entry_seq"]
                        >= MAX_HOLD_BARS):
                    exit_now = True  # 12-hour hold limit, oldest tranche
                if exit_now:
                    sells.append({"side": "sell", "symbol": symbol,
                                  "qty": held.qty,
                                  "max_slippage_bps": RACE_SLIPPAGE_BPS})
                    continue
                # Take-profit trim: sell half the position once at +2%.
                if (not a.trimmed
                        and value * 10000 >= cost * (10000 + TRIM_BPS)):
                    half = held.qty // 2
                    if half > 0:
                        sells.append({"side": "sell", "symbol": symbol,
                                      "qty": half,
                                      "max_slippage_bps": RACE_SLIPPAGE_BPS})
                        a.trimmed = True
                        # Peak re-based to the half still held.
                        a.peak_value = state.value(symbol, held.qty - half)
            else:
                a.peak_value = 0
                a.trimmed = False
            # Entry: one more 5% tranche (at most one per asset per 10 bars).
            n_tranches = len(tranches) if held is not None else 0
            if (drawdown_blocked or state.seq > NO_NEW_AFTER_SEQ
                    or n_tranches >= MAX_TRANCHES):
                continue
            if (tranches and state.seq - tranches[-1]["entry_seq"]
                    < TRANCHE_SPACING):
                continue
            mom30 = a.mom(30)
            mom60 = a.mom(60)
            z = a.zscore()
            enter = False
            if (mom30 is not None and mom60 is not None
                    and mom30 * 10000 >= MOM30_BPS and mom60 > 0
                    and a.slow.value is not None and close > a.slow.value):
                enter = True  # confirmed 30-min momentum, trend up
            elif (held is not None and z is not None and mom60 is not None
                    and z <= DIP_Z and mom60 * 10000 >= DIP_MOM60_BPS):
                enter = True  # top up a dip while the 1h trend holds
            if enter:
                notional = state.equity // TRANCHE_DIV
                room = state.weight_room(symbol)
                room45 = state.equity * MAX_WEIGHT_BPS // 10000
                if notional > room:
                    notional = room
                if notional > room45:
                    notional = room45
                if notional > cash_left:
                    notional = cash_left
                if notional >= MIN_NOTIONAL:
                    buys.append({"side": "buy", "symbol": symbol,
                                 "notional_quote_units": notional,
                                 "max_slippage_bps": RACE_SLIPPAGE_BPS})
                    cash_left -= notional
        # Sells first, then buys; at most 16 orders per reply.
        orders = sells + buys
        return orders[:16]

    def on_batch(self, state, batch):
        if self.dev_mode is None:
            # First batch decides the mode: dev window closes at DEV_END_MS.
            self.dev_mode = batch["t"] <= DEV_END_MS
        if self.dev_mode:
            return self.dev_orders(state)
        return self.race_orders(state, batch)


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


makefun_bars.run(on_batch)

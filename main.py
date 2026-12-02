"""Selective trend rider for tokenized stocks (NVDAX, QQQX, SPYX, TSLAX).

Speaks agent-fun/bars-replay/v1 through the vendored SDK shim. Long only,
no leverage, $1,000 of paper money. One independent trend state machine per
symbol: an EMA trend filter, a pullback entry that scales in with two
tranches of 20% of equity, and trailing / stop / time exits, plus an
equity drawdown circuit breaker. A long cooldown after each exit keeps
the bot out of the chop that follows a finished run.

Deterministic: every decision is a function of the bars received, the
account the harness reports, and the batch sequence number. No clock, no
environment, no randomness. Orders decided on the batch of the bars that
close at minute t fill at the next bar's open, so entries and exits are
judged on closes, and timing (cooldowns, holding periods, the trailing
arm) is counted in batch seqs, never in fill_bar: the harness reports
fill_bar as a millisecond timestamp, not a bar index.

Costs: a full-size round trip pays about 42 bps (10 bps fee each way, 5 bps
modelled slippage each way, plus price impact on deep pools), so a trade
has to catch a move clearly larger than that. Entries therefore require a
rising slow EMA, a volatility floor, and a breakout or a pullback that
turns back up; exits take the trend while it runs and cut it when it
fails.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- Predeclared parameters (one small candidate set; tuned on the dev window) ---
FAST = 30              # fast EMA span, bars
SLOW = 120             # slow EMA span, bars
TREND_LOOKBACK = 10    # bars over which the slow EMA must be rising
BREAKOUT_BARS = 30     # highest-high lookback for breakout entries
PULLBACK_BARS = 10     # bars over which a touch of the fast EMA counts
ATR_BARS = 30          # bars for the mean-absolute-move volatility gauge
ATR_MIN_BPS = 0.7      # need at least this much 1-minute movement; low enough
                       # that the quiet symbols may trade in active hours
ATR_MAX_BPS = 40.0     # skip absurdly violent stretches
ENTRY_MODE = "pullback"  # "breakout", "pullback", or "both"
SIZE_BPS = 1333        # ~13.3% of equity per tranche (up to MAX_TRANCHES per symbol)
MAX_TRANCHES = 3       # entries scale in: first tranche on the pullback signal,
                       # more on a fresh pullback or a new high at least
                       # TRANCHE_GAP_BARS later; total about 40% of equity
TRANCHE_GAP_BARS = 30  # bars between tranches of one position
STOP_BPS = 200         # hard stop below the average entry cost, bps
TRAIL_ARM_BPS = 150    # arm the trailing exit once up this much, bps
TRAIL_GIVEBACK_BPS = 100  # exit when the close falls this far below the peak
TIME_EXIT_BARS = 180   # exit a stale position after this many bars
COOLDOWN_BARS = 60     # bars after an exit before the symbol may re-enter
ENTRY_LAST_SEQ = 1250  # no new entries in the last 190 bars, so a position
                       # always has room to exit on its own before the end
                       # (an entry later than this would be flattened, and a
                       # flatten does not count toward the trade guardrail)
MAX_SLIPPAGE_BPS = 200  # cap on the fill vs the close the order was decided on
DD_BREAKER_BPS = 1000  # 10% equity drawdown from the running peak: flatten, halt
LOSER_HALT = 3         # consecutive losing round trips -> halt new entries
LOSER_HALT_BARS = 120
MIN_HISTORY = 60       # bars of history before a symbol may trade
MIN_TRADE_USDC = 100   # skip an entry sized below this (micro-USDC units below)
MOMO_BARS = 60         # bars for the hourly-momentum entry trigger
MOMO_MIN_BPS = 0       # >0: enter on hourly momentum alone (>= this many bps
                       #   over MOMO_BARS bars) instead of breakout/pullback
TREND_EXIT_ON = False  # exit when the fast EMA crosses back below the slow
HOUR_START = -1        # UTC hour window for new entries; -1 disables the filter
HOUR_END = -1

BPS = 10_000
MICRO = 1_000_000  # micro-USDC per USDC


class SymbolState:
    """Per-symbol price history and open-position tracking."""

    __slots__ = (
        "closes", "highs", "emas_fast", "emas_slow", "abs_rets",
        "entry_price", "entry_seq", "peak", "armed", "qty", "cost",
        "cooldown_until", "tranches", "last_tranche_seq",
    )

    def __init__(self):
        self.closes = []       # int closes, price_scale units, oldest first
        self.highs = []        # int highs, same order
        self.emas_fast = []    # float fast EMA after each bar
        self.emas_slow = []    # float slow EMA after each bar
        self.abs_rets = []     # float |close/prev - 1| in bps, last ATR_BARS
        self.entry_price = None  # int average-cost price of the open position
        self.entry_seq = None
        self.peak = None       # int highest close since entry
        self.armed = False     # trailing exit armed
        self.qty = 0           # int qty held, per my own fill records
        self.cost = 0          # int notional spent on the open position
        self.cooldown_until = -1
        self.tranches = 0      # buy tranches filled for the open position
        self.last_tranche_seq = -1

    def update(self, close, high):
        """Fold one new bar into the history (closes, EMAs, volatility)."""
        prev = self.closes[-1] if self.closes else None
        self.closes.append(close)
        self.highs.append(high)
        if prev is None:
            self.emas_fast.append(float(close))
            self.emas_slow.append(float(close))
        else:
            af = 2.0 / (FAST + 1)
            a_slow = 2.0 / (SLOW + 1)
            self.emas_fast.append(self.emas_fast[-1] + af * (close - self.emas_fast[-1]))
            self.emas_slow.append(self.emas_slow[-1] + a_slow * (close - self.emas_slow[-1]))
            self.abs_rets.append(abs(close - prev) * BPS / prev)
            if len(self.abs_rets) > ATR_BARS:
                self.abs_rets.pop(0)
        if len(self.closes) > 400:
            self.closes.pop(0)
            self.highs.pop(0)
            self.emas_fast.pop(0)
            self.emas_slow.pop(0)

    def atr_bps(self):
        if not self.abs_rets:
            return 0.0
        return sum(self.abs_rets) / len(self.abs_rets)

    def trend_up(self):
        """Fast above slow, slow rising over TREND_LOOKBACK bars, price above slow."""
        n = len(self.emas_slow)
        if n <= TREND_LOOKBACK:
            return False
        return (
            self.emas_fast[-1] > self.emas_slow[-1]
            and self.emas_slow[-1] > self.emas_slow[-1 - TREND_LOOKBACK]
            and self.closes[-1] > self.emas_slow[-1]
        )

    def breakout(self):
        """Close above the highest high of the BREAKOUT_BARS bars before this one."""
        if len(self.highs) <= BREAKOUT_BARS:
            return False
        prev_high = max(self.highs[-BREAKOUT_BARS - 1:-1])
        close = self.closes[-1]
        return close > prev_high and (close - prev_high) * BPS // prev_high >= 1

    def pullback_turn(self):
        """A close touched the fast EMA within PULLBACK_BARS bars, now back above it."""
        if len(self.closes) <= PULLBACK_BARS:
            return False
        touched = any(
            self.closes[-1 - i] <= self.emas_fast[-1 - i]
            for i in range(1, PULLBACK_BARS + 1)
        )
        return touched and self.closes[-1] > self.emas_fast[-1]

    def momo_bps(self, n):
        """Close vs the close n bars ago, in bps (None without the history)."""
        if len(self.closes) <= n:
            return None
        base = self.closes[-1 - n]
        return (self.closes[-1] - base) * BPS // base


class Bot:
    def __init__(self):
        self.sym = {}          # symbol -> SymbolState
        self.pending = {}      # symbol -> (client_id, side)
        self.peak_equity = 0
        self.halted = False
        self.halt_until = -1
        self.consec_losers = 0

    def on_hello(self, state):
        for sym in state.symbols:
            self.sym[sym] = SymbolState()
        self.peak_equity = state.equity

    def on_batch(self, state, batch):
        # 1. Fold the new bars into history.
        for bar in batch["bars"]:
            st = self.sym.get(bar["symbol"])
            if st is not None:
                st.update(int(bar["c"]), int(bar["h"]))

        # 2. Resolve pending orders from the fills of this batch.
        for fill in batch["fills"]:
            sym = fill["symbol"]
            pend = self.pending.get(sym)
            if pend is None or pend[0] != fill["client_id"]:
                continue
            del self.pending[sym]
            st = self.sym[sym]
            if fill["status"] != "filled":
                if pend[1] == "buy":
                    st.cooldown_until = max(st.cooldown_until, state.seq + 5)
                continue
            if pend[1] == "buy":
                st.entry_price = int(fill["price"])
                st.entry_seq = state.seq if st.entry_seq is None else st.entry_seq
                st.peak = st.entry_price if st.peak is None else max(st.peak, st.entry_price)
                st.armed = False
                st.qty = int(fill["qty"])
                st.cost = int(fill["notional_quote_units"])
                st.tranches += 1
                st.last_tranche_seq = state.seq
            else:
                realised = int(fill["notional_quote_units"]) - st.cost
                if realised < 0:
                    self.consec_losers += 1
                    if self.consec_losers >= LOSER_HALT:
                        self.halt_until = max(self.halt_until, state.seq + LOSER_HALT_BARS)
                        self.consec_losers = 0
                else:
                    self.consec_losers = 0
                st.entry_price = None
                st.entry_seq = None
                st.peak = None
                st.armed = False
                st.qty = 0
                st.cost = 0
                st.tranches = 0
                st.last_tranche_seq = -1
                st.cooldown_until = max(st.cooldown_until, state.seq + COOLDOWN_BARS)

        # 3. Reconcile with the account the harness reports (authoritative).
        for sym, st in self.sym.items():
            pos = state.positions.get(sym)
            if pos is None:
                if st.entry_price is not None and sym not in self.pending:
                    # Position vanished without a sell of mine: drop the record.
                    st.entry_price = None
                    st.entry_seq = None
                    st.peak = None
                    st.armed = False
                    st.qty = 0
                    st.cost = 0
                    st.tranches = 0
                    st.last_tranche_seq = -1
            elif st.entry_price is None and sym not in self.pending:
                # A position I did not open (or one whose fill I missed): adopt
                # it at its cost-implied entry price so exits still work.
                qty = int(pos.qty)
                cost = int(pos.cost)
                if qty > 0 and cost > 0:
                    scale = state.symbols[sym]["qty_scale"] + state.symbols[sym]["price_scale"]
                    price = cost * 10 ** scale // (qty * 10 ** state.hello["capital"]["quote_scale"])
                    st.entry_price = price
                    st.entry_seq = state.seq
                    st.peak = price
                    st.armed = False
                    st.qty = qty
                    st.cost = cost
                    st.tranches = 1
                    st.last_tranche_seq = state.seq
            elif st.entry_price is not None:
                st.qty = int(pos.qty)
                st.cost = int(pos.cost)
                if st.qty > 0 and st.cost > 0:
                    # Keep the exit anchor on the true average cost, which
                    # moves when a second tranche is added.
                    scale = state.symbols[sym]["qty_scale"] + state.symbols[sym]["price_scale"]
                    st.entry_price = st.cost * 10 ** scale // (st.qty * 10 ** state.hello["capital"]["quote_scale"])

        # 4. Equity peak and the drawdown circuit breaker.
        if state.equity > self.peak_equity:
            self.peak_equity = state.equity
        if (
            not self.halted
            and self.peak_equity > 0
            and state.equity * BPS <= self.peak_equity * (BPS - DD_BREAKER_BPS)
        ):
            self.halted = True
        if state.seq < self.halt_until:
            halted_now = True
        else:
            halted_now = self.halted

        orders = []
        if state.warming_up:
            return orders

        # 5. Flatten everything if the breaker tripped.
        if self.halted:
            for sym, st in self.sym.items():
                if sym in self.pending:
                    continue
                pos = state.positions.get(sym)
                if pos is not None and int(pos.qty) > 0:
                    cid = state.client_id()
                    orders.append({
                        "side": "sell", "symbol": sym, "client_id": cid,
                        "qty": str(int(pos.qty)),
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    })
                    self.pending[sym] = (cid, "sell")
            return orders

        # 6. Exits: stop, trailing, trend, time.
        for sym, st in self.sym.items():
            if st.entry_price is None or sym in self.pending:
                continue
            pos = state.positions.get(sym)
            if pos is None or int(pos.qty) <= 0:
                continue
            close = state.close(sym)
            if close is None:
                continue
            if close > st.peak:
                st.peak = close
            if not st.armed and st.peak * BPS >= st.entry_price * (BPS + TRAIL_ARM_BPS):
                st.armed = True
            sell = False
            if close * BPS <= st.entry_price * (BPS - STOP_BPS):
                sell = True  # hard stop
            elif st.armed and close * BPS <= st.peak * (BPS - TRAIL_GIVEBACK_BPS):
                sell = True  # trailing exit
            elif TREND_EXIT_ON and len(st.emas_fast) > 1 and st.emas_fast[-1] < st.emas_slow[-1]:
                sell = True  # trend turned
            elif st.entry_seq is not None and state.seq - st.entry_seq >= TIME_EXIT_BARS:
                sell = True  # stale position
            if sell:
                cid = state.client_id()
                orders.append({
                    "side": "sell", "symbol": sym, "client_id": cid,
                    "qty": str(int(pos.qty)),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                self.pending[sym] = (cid, "sell")

        # 7. Entries: first tranche on the pullback signal, a second tranche
        # on a fresh pullback while the trend holds.
        if not halted_now and state.seq < ENTRY_LAST_SEQ:
            hour = (batch["t"] // 3600000) % 24 if HOUR_START >= 0 else -1
            hour_ok = HOUR_START < 0 or HOUR_START <= hour < HOUR_END
            spent = 0
            for sym in state.symbols:
                st = self.sym[sym]
                if sym in self.pending:
                    continue
                if len(st.closes) < MIN_HISTORY:
                    continue
                if not hour_ok:
                    continue
                atr = st.atr_bps()
                if atr < ATR_MIN_BPS or atr > ATR_MAX_BPS:
                    continue
                if not st.trend_up():
                    continue
                if st.entry_price is None:
                    if state.seq < st.cooldown_until:
                        continue
                    if MOMO_MIN_BPS > 0:
                        momo = st.momo_bps(MOMO_BARS)
                        if momo is None or momo < MOMO_MIN_BPS:
                            continue
                    elif ENTRY_MODE == "breakout":
                        if not st.breakout():
                            continue
                    elif ENTRY_MODE == "pullback":
                        if not st.pullback_turn():
                            continue
                    elif not (st.breakout() or st.pullback_turn()):
                        continue
                else:
                    # Add a tranche: trend still up, fresh pullback or a new
                    # high since entry (pyramid into strength), gap kept.
                    if st.tranches >= MAX_TRANCHES:
                        continue
                    if state.seq - st.last_tranche_seq < TRANCHE_GAP_BARS:
                        continue
                    close_now = state.close(sym)
                    if not st.pullback_turn() and not (
                        close_now is not None and st.peak is not None and close_now > st.peak
                    ):
                        continue
                notional = SIZE_BPS * state.equity // BPS
                room = state.weight_room(sym)
                if room < notional:
                    notional = room
                cash_left = state.cash - spent
                if cash_left < notional:
                    notional = cash_left
                if notional < MIN_TRADE_USDC * MICRO:
                    continue
                cid = state.client_id()
                orders.append({
                    "side": "buy", "symbol": sym, "client_id": cid,
                    "notional_quote_units": str(notional),
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })
                self.pending[sym] = (cid, "buy")
                spent += notional

        return orders


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch, on_hello=bot.on_hello)


if __name__ == "__main__":
    main()

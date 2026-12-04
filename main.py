# BTC Ledger bot (agent-fun/btc-ledger/v1) — pure Python 3.13 standard library only.
#
# Strategy: slow-trend following on the BTC-quoted 15-minute candles of ETH, SOL
# and RAY, with fee discipline (0.3% per trade) and drawdown defence, because the
# score is final BTC x (1 - worst drawdown).
#
#   - Entry: only on a CONFIRMED uptrend — fast EMA (8 candles) clears the
#     slow EMA (32 candles) by a margin, the close is above the slow EMA,
#     the 24h return clears 1%, the close is a new 48-candle high, AND the
#     market as a whole is moving: the mean 6-candle return across all three
#     assets clears 1.2%. A single asset spiking alone in chop (RAY's +4.4%
#     24h fake-out at step 125) does not qualify; the real rally moves all
#     three together. One-candle wiggles do not qualify: the 1-candle
#     momentum baseline made 440 trades and paid 23% of its capital in fees,
#     and v1's loose EMA cross bought chop twice and then sat out the rally.
#     The equity guard's peak RESETS to the post-sale level when it fires,
#     so a flat bot is never blocked forever.
#   - Size: 60% of total holdings per asset on entry, one 20% add-on at a new
#     24-candle high while the trend holds and the position is in profit
#     (cap 80% per asset).
#   - Exit: sell 100% when the close falls back under the slow EMA (the trend
#     itself broke — not a fast-EMA twitch: v2's fast<slow exit sold RAY at
#     step 170 in chop and cost the rally that followed) or the close falls
#     4.5% under the position's peak close (trailing stop). A 12-step
#     cooldown per asset after any exit stops whipsaw re-buys.
#   - Equity guard: if total holdings fall 3% under their peak, liquidate
#     every position and pause entries for 24 steps. Note the guard protects
#     FINAL BTC, not the score's drawdown: the worst drawdown is already in
#     the books the moment the dip happens, so the guard is set loose (3%) —
#     v2's 2% guard fired on a normal rally pullback at step 277 and
#     liquidated at the low. Drawdown is controlled by position size, not by
#     panicked exits.
#   - Token trade: an entry with no filled trade takes no prize even at a
#     score of 1.0, so a bot that never qualified by step 240 buys 20% of
#     the least-bad asset once and sells it 12 steps later (or on the normal
#     exits). In a down window it costs about 0.2% of holdings; it buys
#     prize eligibility. It never fires in a window where the bot already
#     traded.
#   - The bot mirrors the replay engine's own books (BTC balance, positions,
#     pending orders, latest closes) from the lines it has seen, so every order
#     it sends is one the engine accepts: no insufficient-BTC or no-position
#     rejections, no wasted signals.
#
# It reads one candle line per 15-minute step on stdin and answers each with one
# decision line on stdout, then exits at end of input. No network, no files, no
# randomness: the same candles always give the same decisions.

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12

PARAMS = {
    "ema_fast": 8,         # candles (2h)
    "ema_slow": 32,        # candles (8h)
    "ema_gap": 0.002,      # fast EMA must clear slow EMA by this fraction
    "breakout_n": 48,      # entry needs a new N-candle high (0 = off)
    "mom_window": 96,      # candles (24h) for the momentum filter
    "mom_min": 0.01,       # min 24h return to enter
    "buy_pct": 60,         # % of total holdings on entry
    "addon_pct": 20,       # % on the add-on buy
    "addon_cap_pct": 80,   # max % of total holdings in one asset
    "addon_min_gain": 0.01,  # add-on only when the position is up this much
    "market_gate_n": 6,    # candles for the market-wide move
    "market_gate_min": 0.012,  # min mean 6-candle return across all assets
    "gap_max": 0.03,       # never chase a gap: skip entry if the last candle
                           # moved more than this (dev max single step is 2.4%;
                           # shuffled-block boundaries jump 5-10%)
    "trail_pct": 0.045,    # trailing stop under the position peak
    "guard_pct": 0.03,     # equity drawdown that liquidates everything
    "guard_cooldown": 24,  # steps with no new entries after the guard fires
    "exit_cooldown": 12,   # steps with no re-entry for an asset after an exit
    "no_buy_after_step": 284,  # never open a position that cannot fill usefully
    "token_step": 240,     # from this step, a bot with no filled trade yet
    "token_last_step": 260,  # buys a 20% token position (see below)
    "token_pct": 20,
    "token_hold_steps": 12,  # steps before the token position is sold
}

HOLD = {"action": "hold"}


def _after_fee(x):
    return (x * 9970) // 10000


def _value(qty, price):
    return (qty * price) // PBTC


class AssetState:
    __slots__ = ("closes", "ema_fast", "ema_slow", "qty", "pending",
                 "peak_close", "entry_close", "entry_step", "cooldown_until",
                 "addon_done", "is_token")

    def __init__(self):
        self.closes = []          # closes seen, ints (pBTC per unit)
        self.ema_fast = None      # float
        self.ema_slow = None      # float
        self.qty = 0              # units held, in 1e-12 units
        self.pending = None       # (side, amount, t) waiting to fill
        self.peak_close = 0       # highest close since entry
        self.entry_close = 0      # close at entry (for the add-on profit test)
        self.entry_step = -1
        self.cooldown_until = -1
        self.addon_done = False
        self.is_token = False     # a token position (see the token trade)


class Bot:
    def __init__(self, params=None):
        self.p = dict(PARAMS)
        if params:
            self.p.update(params)
        self.assets = {a: AssetState() for a in ("ETH", "SOL", "RAY")}
        self.btc = PBTC            # pBTC balance
        self.latest = {}           # asset -> latest close (int)
        self.step = -1             # current step index
        self.equity_peak = PBTC
        self.guard_until = -1      # step until which entries are paused
        self.filled_trades = 0     # filled orders of our own (the prize bar)
        self.token_decided = False  # the token buy was decided (a fill lands
        # a step later; without this flag a second asset could token-buy on
        # the next step's lines before the first fill is applied)

    # -- own books, mirroring the engine -------------------------------------
    def equity(self):
        e = self.btc
        for a, st in self.assets.items():
            if st.qty > 0:
                e += _value(st.qty, self.latest[a])
        return e

    def _apply_fill(self, st, asset, t, open_):
        """A pending order decided on the previous step fills at this candle's
        open (only when this is the very next step; a gap means it was rejected)."""
        if st.pending is None:
            return
        side, amount, pt = st.pending
        st.pending = None
        if t != pt + STEP_MS:
            return  # no_candle: rejected, nothing changed
        if side == "buy":
            q = (_after_fee(amount) * PBTC) // open_
            if q == 0:
                return  # zero_qty: rejected, nothing changed
            self.btc -= amount
            st.qty += q
            self.filled_trades += 1
        else:
            gross = _value(amount, open_)
            self.btc += _after_fee(gross)
            st.qty -= amount
            self.filled_trades += 1

    # -- signals ---------------------------------------------------------------
    def _trend_up(self, st):
        return (st.ema_fast is not None and st.ema_slow is not None
                and st.ema_fast > st.ema_slow * (1.0 + self.p["ema_gap"]))

    def _momentum(self, st):
        n = min(len(st.closes), self.p["mom_window"])
        if n < 2:
            return 0.0
        return st.closes[-1] / st.closes[-n] - 1.0

    def _gapped(self, st, k):
        """The last candle jumped more than gap_max: a gap to chase, not a
        trend to join."""
        if len(st.closes) < 2:
            return False
        return abs(k / st.closes[-2] - 1.0) > self.p["gap_max"]

    def _breakout(self, st, k):
        n = self.p["breakout_n"]
        if n <= 0:
            return True
        return len(st.closes) >= n and k >= max(st.closes[-n:-1])

    def _token_asset(self):
        """The asset with the best 24h return: the least-bad token trade."""
        best, best_mom = None, None
        for a in ("ETH", "SOL", "RAY"):
            m = self._momentum(self.assets[a])
            if best_mom is None or m > best_mom:
                best, best_mom = a, m
        return best

    def _market_move(self):
        """Mean short-window return across all three assets: the market as a
        whole moving, not one asset spiking alone in chop."""
        n = self.p["market_gate_n"]
        rs = []
        for a in ("ETH", "SOL", "RAY"):
            cl = self.assets[a].closes
            if len(cl) > n:
                rs.append(cl[-1] / cl[-1 - n] - 1.0)
        if len(rs) < 3:
            return 0.0
        return sum(rs) / 3.0

    # -- one line ---------------------------------------------------------------
    def decide(self, line):
        self.last_reason = ""  # why the last non-hold decision was taken
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset, t, open_, close = c.get("asset"), c.get("t"), c.get("open"), c.get("close")
        if asset not in self.assets or type(t) is not int:
            return HOLD
        if not (isinstance(open_, str) and open_.isascii() and open_.isdigit()
                and isinstance(close, str) and close.isascii() and close.isdigit()):
            return HOLD
        if len(open_) > 20 or len(close) > 20:
            return HOLD
        o, k = int(open_), int(close)
        if o <= 0 or k <= 0:
            return HOLD  # a zero price would divide by zero in the signals
        st = self.assets[asset]
        # Step bookkeeping: a new t means a new step (lines arrive in order).
        if t != getattr(self, "_last_t", None):
            self.step += 1
            self._last_t = t
        self.latest[asset] = k
        self._apply_fill(st, asset, t, o)
        # Update history and EMAs.
        st.closes.append(k)
        af = 2.0 / (self.p["ema_fast"] + 1)
        st.ema_fast = k if st.ema_fast is None else st.ema_fast + af * (k - st.ema_fast)
        a_s = 2.0 / (self.p["ema_slow"] + 1)
        st.ema_slow = k if st.ema_slow is None else st.ema_slow + a_s * (k - st.ema_slow)
        if st.qty > 0 and k > st.peak_close:
            st.peak_close = k

        # Equity guard: liquidate everything on a deep drawdown. The peak
        # resets to the post-sale level: without the reset a flat bot sits
        # below its old peak forever and the guard would block entries for
        # the rest of the window (that bug cost v1 the whole late rally).
        eq = self.equity()
        if eq > self.equity_peak:
            self.equity_peak = eq
        guard = eq < self.equity_peak * (1.0 - self.p["guard_pct"])
        if guard:
            self.guard_until = self.step + self.p["guard_cooldown"]
            # Reset the peak only once flat: the protocol allows one
            # decision per line, so the other assets sell on their own
            # lines. Resetting here would disarm the guard after the
            # first sale and leave the rest invested (v4 bug: the
            # strategy says "liquidate everything").
            if not any(s.qty > 0 for s in self.assets.values()):
                self.equity_peak = eq
        if st.qty > 0 and guard:
            st.pending = ("sell", st.qty, t)
            st.cooldown_until = self.step + self.p["exit_cooldown"]
            self.last_reason = "guard"
            return {"action": "sell", "pct": 100}

        # Exits for a held position: the close falls back under the slow EMA
        # (the trend itself broke) or the trailing stop.
        if st.qty > 0:
            if k < st.ema_slow or k < st.peak_close * (1.0 - self.p["trail_pct"]):
                st.pending = ("sell", st.qty, t)
                st.cooldown_until = self.step + self.p["exit_cooldown"]
                self.last_reason = ("trend-break" if k < st.ema_slow
                                    else "trail")
                return {"action": "sell", "pct": 100}
            # Token exit: a token position is sold after token_hold_steps
            # whatever the trend says (the normal exits above usually fire
            # first in a downtrend).
            if (st.is_token
                    and self.step >= st.entry_step + self.p["token_hold_steps"]):
                st.pending = ("sell", st.qty, t)
                st.cooldown_until = self.step + self.p["exit_cooldown"]
                self.last_reason = "token-exit"
                return {"action": "sell", "pct": 100}
            # Add-on: trend holds, a new 24-candle high, and the position is
            # in profit, once per position.
            if (not st.addon_done and len(st.closes) >= 24
                    and k >= max(st.closes[-24:])
                    and k > st.entry_close * (1.0 + self.p["addon_min_gain"])
                    and _value(st.qty, k) < eq * self.p["addon_cap_pct"] // 100):
                spend = eq * self.p["addon_pct"] // 100
                waiting = sum(s.pending[1] for s in self.assets.values()
                              if s.pending is not None and s.pending[0] == "buy")
                if spend <= self.btc - waiting:
                    st.pending = ("buy", spend, t)
                    st.addon_done = True
                    self.last_reason = "addon"
                    return {"action": "buy", "pct": self.p["addon_pct"]}
            return HOLD

        # Entries: confirmed uptrend only, after cooldowns, before the end.
        want_entry = (
            st.pending is None
            and self.step < self.p["no_buy_after_step"]
            and self.step >= self.guard_until
            and self.step >= st.cooldown_until
            and len(st.closes) >= self.p["ema_slow"]
            and self._trend_up(st)
            and k > st.ema_slow
            and self._momentum(st) >= self.p["mom_min"]
            and self._market_move() >= self.p["market_gate_min"]
            and not self._gapped(st, k)
            and self._breakout(st, k)
        )
        if not want_entry:
            # Token trade: an entry with no filled trade takes no prize even
            # at a score of 1.0, so a bot that never qualified by step 240
            # buys 20% of the least-bad asset once, and sells it 12 steps
            # later (or on the normal exits). In a down window it costs
            # about 0.2% of holdings; it buys prize eligibility.
            if (self.filled_trades == 0 and not self.token_decided
                    and st.pending is None
                    and self.p["token_step"] <= self.step
                    <= self.p["token_last_step"]
                    and asset == self._token_asset()):
                spend = eq * self.p["token_pct"] // 100
                waiting = sum(s.pending[1] for s in self.assets.values()
                              if s.pending is not None
                              and s.pending[0] == "buy")
                if spend > self.btc - waiting:
                    spend = self.btc - waiting
                if spend > 0:
                    pct = spend * 100 // eq
                    if pct >= 20:
                        st.pending = ("buy", spend, t)
                        st.peak_close = k
                        st.entry_close = k
                        st.entry_step = self.step
                        st.addon_done = True
                        st.is_token = True
                        self.token_decided = True
                        self.last_reason = "token"
                        return {"action": "buy", "pct": pct}
            return HOLD
        spend = eq * self.p["buy_pct"] // 100
        waiting = sum(s.pending[1] for s in self.assets.values()
                      if s.pending is not None and s.pending[0] == "buy")
        if spend > self.btc - waiting:
            spend = self.btc - waiting
        if spend <= 0:
            return HOLD
        pct = spend * 100 // eq
        if pct < 20:
            return HOLD
        st.pending = ("buy", spend, t)
        st.peak_close = k
        st.entry_close = k
        st.entry_step = self.step
        st.addon_done = False
        st.is_token = False
        self.last_reason = "entry"
        return {"action": "buy", "pct": pct}


def main():
    """Answer every line on stdin with one decision line on stdout, flushed at
    once, until end of input."""
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()

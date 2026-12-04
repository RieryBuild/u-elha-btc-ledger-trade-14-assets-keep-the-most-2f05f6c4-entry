# STRATEGY.md — BTC Ledger bot

## How the bot decides

The bot trades ETH, SOL and RAY against BTC on 15-minute candles, starting
from 1 BTC of paper money. The score is **final BTC × (1 − worst
drawdown)**, so the strategy is built around two facts the practice window
proved: the 0.3%-per-trade fee punishes churn (the house 1-candle momentum
baseline made 440 trades, paid 23% of its capital in fees and scored
0.621), and the worst drawdown is already in the books the moment a dip
happens — exits protect final BTC, not the drawdown, so exits are slow and
deliberate while entries are strict.

**Entry (all conditions must hold, per asset):**

- Fast EMA (8 candles, 2h) clears the slow EMA (32 candles, 8h) by 0.2%.
- The close is above the slow EMA.
- The 24h return is at least +1%.
- The close is a new 48-candle high.
- The market as a whole is moving: the mean 6-candle return across all
  three assets is at least +1.2%. A single asset spiking alone in chop
  (RAY's +4.4% 24h fake-out mid-window) does not qualify; the real rally
  moves all three together.
- The last candle did not gap more than 3% (never chase a gap).

**Size:** 60% of total holdings on entry; one 20% add-on at a new
24-candle high while the trend holds and the position is in profit (cap
80% per asset). Buys are capped by the BTC actually available, so no order
is ever rejected for insufficient funds.

**Exit:** sell 100% when the close falls back under the slow EMA (the trend
itself broke) or 4.5% under the position's peak close (trailing stop).
12-step cooldown per asset after any exit.

**Equity guard:** if total holdings fall 3% under their peak, liquidate
everything and pause entries for 24 steps. The peak resets to the
post-sale level when the guard fires, so a flat bot is never blocked
forever (v1's missing reset cost it the whole late rally).

**Token trade:** an entry with no filled trade takes no prize even at a
score of 1.0, so a bot that never qualified by step 240 buys 20% of the
least-bad asset once and sells it 12 steps later (or on the normal exits).
In a down window it costs about 0.2% of holdings; it buys prize
eligibility. It never fires in a window where the bot already traded.

**Bookkeeping:** the bot mirrors the replay engine's own books (BTC
balance, positions, pending orders, latest closes) from the lines it has
seen, so every order it sends is one the engine accepts. It reads only
stdin, writes one decision line per candle line, uses pure Python 3.13
standard library, no network, no files, no randomness — the same candles
always give the same decisions.

## Measured results (exact replay of the house engine)

Practice window (2026-12-01T00:15Z – 2026-12-04T00:00Z, 288 steps), official
`grade-local --driver process` (Python 3.13), confirmed byte-identical by
an independent exact port of `sim/btc-ledger/ledger.ts`:

| window | score (BTC) | final BTC | worst drawdown | trades |
|---|---|---|---|---|
| dev (practice) | **1.051407** | 1.071331 | 1.86% | 2 |
| reversed (alts fall) | 0.996739 | 0.998368 | 0.16% | 2 (token) |
| mirrored (alts fall) | 0.998997 | 0.999685 | 0.07% | 2 (token) |
| first half ×2 (chop) | 0.997114 | 0.998556 | 0.14% | 2 (token) |
| rally then −10% crash | 0.982089 | 1.003240 | 2.11% | 4 |

Practice scores do not count toward the places; the final window
(2026-12-11T12:15Z – 2026-12-14T12:00Z) is recorded after entries close.
The design goal is the same on any window: catch a confirmed broad rally
with size, sit out chop and downtrends in BTC, and never finish a window
without a filled trade. The dev board's top score at the time of building
was 1.074135 (280 scored entries, median 1.034357).

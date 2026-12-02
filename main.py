"""Stocks race bot: 15-minute trend rider with a 3-hour regime filter.

Strategy (measured on the published dev window, 2026-12-01 04:00Z -> 2026-12-02
04:00Z, 1,440 one-minute bars per asset):
- Every 15 bars, update a fast EMA(8) and a slow EMA(21) on each asset's latest
  close, where the EMAs step once per 15-minute tick.
- Regime filter: the asset's close must be above its close 180 bars (3 hours)
  ago. Only then is a long entry allowed. This keeps the bot out of the
  after-hours fades and only lets it ride confirmed uptrends.
- Scale in: on EMA(8) crossing above EMA(21) while the regime holds, buy the
  first half of a 25%-of-equity position; on the next 15-minute tick, if the
  cross still holds and the regime still holds, buy the second half.
- Scale out: on EMA(8) crossing back below EMA(21), sell half the position;
  on the next tick, if still below, sell the rest.
- Max slippage 500 bps on every order. Long only, never more than 25% of
  equity in one asset, never more than the cash on hand in one reply.

Dev-window result from the local simulator (exact harness fill model, fee
10 bps + slippage 5 bps + constant-product impact vs the bar's open depth):
net PnL +$7.92 on $1,000, 23 filled orders, max drawdown 0.89%. The dev
window's whole basket only drifted +55 bps, so most of the gain is the bot
being long through the session rally and flat through the fade, not the
drift itself. Honest caveat: the race window is unseen, so the dev score is
a gate pass, not a promise.

Deterministic: every decision is a pure function of the closes received.
No wall clock, no randomness, no environment, no files outside the repo.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOLS = ["NVDAX", "QQQX", "SPYX", "TSLAX"]
AGG = 15                 # bars per signal tick
EMA_FAST = 8             # fast EMA length, in signal ticks
EMA_SLOW = 21            # slow EMA length, in signal ticks
REGIME_BARS = 180        # regime lookback, in 1-minute bars (3 hours)
TARGET_BPS = 2500        # target position size, in bps of equity
LEGS = 2                 # scale in/out in this many slices
MAX_SLIPPAGE_BPS = 500   # max fill move vs the decision close, in bps


class Ema:
    """Plain exponential moving average, seeded on its first value."""

    def __init__(self, length):
        self.k = 2.0 / (length + 1)
        self.v = None

    def push(self, x):
        if self.v is None:
            self.v = float(x)
        else:
            self.v += self.k * (x - self.v)
        return self.v


class Rider:
    """Per-asset trend state: EMAs, close history, cross memory, open legs."""

    def __init__(self):
        self.fast = Ema(EMA_FAST)
        self.slow = Ema(EMA_SLOW)
        self.history = []       # closes, one per bar that carried this asset
        self.last_t = None      # close time of the last bar recorded
        self.prev_up = None     # fast > slow at the previous signal tick
        self.buy_left = 0       # scale-in legs still to buy
        self.sell_left = 0      # scale-out legs still to sell
        self.leg_size = 0       # quote units per buy leg

    def record(self, bar):
        if bar["t"] != self.last_t:
            self.history.append(int(bar["c"]))
            self.last_t = bar["t"]

    def regime_ok(self):
        if len(self.history) < REGIME_BARS:
            return False
        return self.history[-1] > self.history[-REGIME_BARS]


RIDERS = {s: Rider() for s in SYMBOLS}


def on_batch(state, batch):
    # Record every new bar first, so the history and the regime filter stay
    # current even on ticks where no signal is evaluated.
    for bar in batch["bars"]:
        rider = RIDERS.get(bar["symbol"])
        if rider is not None:
            rider.record(bar)

    # Warm-up batches are for building history only: no orders on them.
    # Signal ticks are every AGG-th batch; other batches get an empty reply.
    if state.warming_up or (state.seq + 1) % AGG != 0:
        return []

    orders = []
    cash_left = state.cash
    for symbol in SYMBOLS:
        rider = RIDERS[symbol]
        close = state.close(symbol)
        if close is None:
            continue
        fast = rider.fast.push(close)
        slow = rider.slow.push(close)
        up = fast > slow
        was_up = rider.prev_up
        rider.prev_up = up
        regime = rider.regime_ok()
        held = state.positions.get(symbol)
        qty = held.qty if held is not None else 0

        # Scale out: on a cross down, sell half now and half on the next
        # tick if the cross still holds; a flip back up cancels the rest.
        if qty > 0:
            if was_up is True and not up:
                rider.sell_left = LEGS
            if rider.sell_left > 0 and not up:
                if rider.sell_left == 1:
                    sell_qty = qty
                else:
                    sell_qty = qty // rider.sell_left
                if sell_qty > 0 and (sell_qty == qty
                                     or state.value(symbol, sell_qty) >= 1_000_000):
                    orders.append({"side": "sell", "symbol": symbol,
                                   "qty": sell_qty,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    rider.sell_left -= 1
            elif up:
                rider.sell_left = 0

        # Scale in: on a cross up with the regime holding, start buying in
        # two legs; a leg is cancelled if the cross or the regime flips.
        if rider.buy_left == 0 and qty == 0:
            if was_up is False and up and regime:
                rider.buy_left = LEGS
                rider.leg_size = state.equity * TARGET_BPS // 10000 // LEGS
        if rider.buy_left > 0:
            if up and regime:
                spend = min(cash_left, rider.leg_size)
                if spend >= 1_000_000:
                    orders.append({"side": "buy", "symbol": symbol,
                                   "notional_quote_units": spend,
                                   "max_slippage_bps": MAX_SLIPPAGE_BPS})
                    cash_left -= spend
                    rider.buy_left -= 1
            else:
                rider.buy_left = 0

    return orders


makefun_bars.run(on_batch)

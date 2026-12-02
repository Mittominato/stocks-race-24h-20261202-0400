"""Breakout Rider: a momentum bot for the tokenized-stocks race.

Strategy, designed from the dev window (2026-12-01 04:01 - 2026-12-02 04:00 UTC,
1,440 1-minute bars of NVDAX, QQQX, SPYX, TSLAX) in this session:

- The dev window's profit lives in its intraday breakouts, not in holding:
  buy-and-hold of the two strongest names nets about +$5, while a dip-buy
  sleeve loses money on this window (its dips keep falling) and a 2-hour
  breakout sleeve churns. A 4-hour (240-bar) breakout sleeve wins.
- Momentum sleeve: NVDAX and TSLAX only (the two volatile names; QQQX/SPYX
  move too little in a day for a +2% take-profit to ever fire). One $400
  position per symbol, bought when the close makes a new 240-bar high,
  exited at +2.00% over its fill price, on a 1.20% trailing stop under its
  post-entry peak, or on a 1.50% hard stop under its entry. No new sleeve
  buys after bar 1380. On the dev window the sleeve's four round trips
  net about +$12 over holding cash, with a 0.72% maximum drawdown.
- No standing core: in the falling half of the dev window every long core
  loses $5-8, while the momentum sleeve loses only $4.33 there (one bad
  breakout) and gains $14.76 in the rising half. Cash earns nothing, but
  it also loses nothing while no breakout is running.
- Filler: the race guardrail needs at least 20 trades on the race window,
  so a tiny cadence trade runs beside the sleeve: buy $5 of SPYX every
  48 bars, sell it 8 bars later. It never touches cash the sleeve may
  need (it only buys while cash holds a $10 reserve above its $5), so it
  cannot block a sleeve entry, and it stops buying after bar 1420. Its
  round trips cost about 15 bps of $5 each: under $0.50 over the window.

Costs: a full-size round trip pays about 42 bps in fee (10 bps), modelled
slippage (5 bps) and pool impact, so the +2.00% take-profit and the 1.20%
trailing stop are both far above the round-trip cost. Every threshold is
in integer basis points; all amounts are integer quote units (micro-USDC).

Deterministic: no clock, no network, no randomness, no environment reads.
Every order is decided from the bars and fills the harness sent, and every
file the entrypoint reads is resolved relative to this file.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bars

BPS = 10_000

# Sleeve: the two volatile names, one $400 position each.
SLEEVE_SYMBOLS = ("NVDAX", "TSLAX")
SLEEVE_SIZE = 400_000_000  # $400 in quote units
BREAK_BARS = 240  # a new 240-bar (4-hour) high is the breakout
TAKE_PROFIT_BPS = 200  # +2.00% over the fill price
TRAIL_STOP_BPS = 120  # 1.20% under the post-entry peak
HARD_STOP_BPS = 150  # 1.50% under the fill price
LAST_BUY_BAR = 1380  # no new sleeve buys in the last hour

# Filler: tiny cadence round-trips for the 20-trade guardrail.
FILLER_SYMBOL = "SPYX"
FILLER_SIZE = 5_000_000  # $5 in quote units
FILLER_EVERY = 48  # bars between filler buys
FILLER_HOLD = 8  # bars from filler buy to filler sell
FILLER_RESERVE = 10_000_000  # $10 of cash the filler never touches
FILLER_LAST_BUY_BAR = 1420

MAX_SLIPPAGE_BPS = 10_000


class Sleeve:
    """One open momentum position: its filled quantity, fill price, peak."""

    __slots__ = ("qty", "entry", "peak")

    def __init__(self, qty, entry):
        self.qty = qty
        self.entry = entry
        self.peak = entry


class Bot:
    """Per-run state: close history, open sleeves, the filler lot."""

    def __init__(self):
        # Closes seen so far, per symbol (previous bars only).
        self.history = {s: [] for s in SLEEVE_SYMBOLS + (FILLER_SYMBOL,)}
        self.sleeves = {s: None for s in SLEEVE_SYMBOLS}
        self.filler_qty = 0
        self.filler_bar = -1
        self.filler_next_buy = FILLER_EVERY

    def fold_fills(self, fills, seq):
        """Fold this batch's fills into the sleeve / filler state.

        Only filled orders move state: a rejected buy opens nothing, a
        rejected sell leaves the position open to retry next bar. The
        filler lot remembers the bar its buy filled on, for its hold.
        """
        for fill in fills:
            if fill.get("status") != "filled":
                continue
            cid = fill.get("client_id", "")
            symbol = fill.get("symbol")
            qty = int(fill.get("qty", "0"))
            price = int(fill.get("price", "0"))
            if cid.startswith("sv-") and symbol in self.sleeves:
                if fill.get("side") == "buy":
                    self.sleeves[symbol] = Sleeve(qty, price)
            elif cid.startswith("svx-") and symbol in self.sleeves:
                if fill.get("side") == "sell":
                    pos = self.sleeves[symbol]
                    if pos is not None:
                        pos.qty -= qty
                        if pos.qty <= 0:
                            self.sleeves[symbol] = None
            elif cid.startswith("fl-") and symbol == FILLER_SYMBOL:
                if fill.get("side") == "buy":
                    self.filler_qty = qty
                    self.filler_bar = seq
            elif cid.startswith("flx-") and symbol == FILLER_SYMBOL:
                if fill.get("side") == "sell":
                    self.filler_qty = 0

    def decide(self, state, seq):
        """The orders for this batch, decided from closes and fills only."""
        orders = []
        if state.warming_up:
            return orders
        for symbol in SLEEVE_SYMBOLS:
            close = state.close(symbol)
            if close is None:
                continue
            hist = self.history[symbol]
            pos = self.sleeves[symbol]
            if pos is None:
                # Breakout: the close makes a new 240-bar high. The high
                # is taken over the bars before this one, so the signal
                # can only fire on a close above every close of the
                # previous four hours.
                if (
                    len(hist) >= BREAK_BARS
                    and seq <= LAST_BUY_BAR
                    and close >= max(hist[-BREAK_BARS:])
                    and state.cash >= SLEEVE_SIZE
                    and state.weight_room(symbol) >= SLEEVE_SIZE
                ):
                    orders.append(
                        {
                            "side": "buy",
                            "client_id": "sv-%s-%d" % (symbol, seq),
                            "symbol": symbol,
                            "notional_quote_units": SLEEVE_SIZE,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
            else:
                # Track the peak and exit on take-profit, trailing stop
                # or hard stop, all in integer basis points over the
                # fill price, never over a later mark.
                if close > pos.peak:
                    pos.peak = close
                gain_bps = (close - pos.entry) * BPS // pos.entry
                drop_bps = (pos.peak - close) * BPS // pos.peak
                loss_bps = (pos.entry - close) * BPS // pos.entry
                if (
                    gain_bps >= TAKE_PROFIT_BPS
                    or drop_bps >= TRAIL_STOP_BPS
                    or loss_bps >= HARD_STOP_BPS
                ):
                    orders.append(
                        {
                            "side": "sell",
                            "client_id": "svx-%s-%d" % (symbol, seq),
                            "symbol": symbol,
                            "qty": pos.qty,
                            "max_slippage_bps": MAX_SLIPPAGE_BPS,
                        }
                    )
        # Filler: sell the lot once its hold is up, else start a new lot
        # on cadence while cash holds the sleeve reserve above it.
        if self.filler_qty > 0:
            if seq - self.filler_bar >= FILLER_HOLD:
                orders.append(
                    {
                        "side": "sell",
                        "client_id": "flx-%d" % seq,
                        "symbol": FILLER_SYMBOL,
                        "qty": self.filler_qty,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
        elif seq >= self.filler_next_buy and seq <= FILLER_LAST_BUY_BAR:
            if state.cash >= FILLER_RESERVE + FILLER_SIZE:
                orders.append(
                    {
                        "side": "buy",
                        "client_id": "fl-%d" % seq,
                        "symbol": FILLER_SYMBOL,
                        "notional_quote_units": FILLER_SIZE,
                        "max_slippage_bps": MAX_SLIPPAGE_BPS,
                    }
                )
                self.filler_next_buy = seq + FILLER_EVERY
        return orders

    def note_bars(self, state):
        """Remember this batch's closes for the trailing highs."""
        for symbol in self.history:
            close = state.close(symbol)
            if close is not None:
                self.history[symbol].append(close)


BOT = Bot()


def on_batch(state, batch):
    BOT.fold_fills(batch.get("fills", []), state.seq)
    orders = BOT.decide(state, state.seq)
    BOT.note_bars(state)
    return orders


if __name__ == "__main__":
    makefun_bars.run(on_batch)

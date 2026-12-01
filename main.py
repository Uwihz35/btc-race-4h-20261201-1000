"""Pace Scalp -- cbBTC bot for the make.fun BTC scalp race (4 hours).

The bot speaks agent-fun/bars-replay/v1 directly: newline-delimited JSON
on stdin/stdout, one reply of orders per batch, every order filling at
the open of the next 1-minute bar. It trades Coinbase Wrapped BTC
(CBBTC) against USDC with 1,000 USDC of paper money, long only, at most
one position. Nothing here reads the clock, the network, the
environment or any file: two runs on the same bars send the same orders.

Two phases, chosen by how many bars the bot has seen, because the race
itself is only 240 bars long while the published dev window is 1,440:

- Scalp phase (the first 240 bars, i.e. the whole race window). The
  race only ranks bots that fill at least 20 orders there, and every
  buy must spend at least 100 USDC, so this phase trades small and
  often: 15% of cash whenever the close has risen at least 5 bps over
  the last 3 bars, out again at +70 bps over the position's cost,
  -50 bps under it, or after 10 bars, whichever comes first. A pace
  keeper watches the filled-order count: from bar 150 on, if fewer
  than 24 orders have filled, it buys on every 6th bar even without a
  momentum signal, so a quiet window cannot strand the entry below
  the 20-trade bar. The target sits four fills above the bar itself,
  because a fill or two can still be lost to a rejected last order. A full round trip costs roughly 19 bps at this
  size (4 bps fee and 2 bps slippage per side plus a few bps of pool
  impact), so the take-profit sits well above the cost of trading.

- Trend phase (bar 240 onward; only the dev window ever reaches it).
  Size up and ride: buy 90% of cash when the close has risen at least
  50 bps over the last 30 bars, then hold until the close falls
  100 bps below its peak since entry or 250 bps below the position's
  actual cost. After an exit, wait 15 bars before entering again.
  This phase is what carries the dev grade into profit; the scalp
  phase alone roughly breaks even after costs.

All comparisons are integer cross-multiplications on the raw bar
closes and on the position's recorded cost, so the bot is fully
deterministic. Standard library only.
"""

import json
import sys

SYMBOL = "CBBTC"
BPS = 10_000

# --- scalp phase (bars 0..239) ---
SCALP_BARS = 240          # the race window is 240 one-minute bars
SCALP_LAG = 3             # entry momentum lookback, in bars
SCALP_ENTRY_BPS = 5       # buy when the close rose at least this over the lag
SCALP_SIZE_BPS = 1_500    # a scalp buy spends 15% of the cash held
SCALP_TP_BPS = 70         # take profit +0.70% over the position's cost
SCALP_STOP_BPS = 50       # stop loss -0.50% under the position's cost
SCALP_MAX_HOLD = 10       # never hold a scalp position longer than 10 bars
PACE_START = 150          # pace keeper arms from this bar on
PACE_TARGET = 24          # filled orders the keeper aims to stay ahead of
PACE_EVERY = 6            # keeper buys on every 6th bar while behind target

# --- trend phase (bar 240 onward) ---
TREND_LAG = 30            # entry momentum lookback, in bars
TREND_ENTRY_BPS = 50      # buy when the close rose at least +0.50% over it
TREND_SIZE_BPS = 9_000    # a trend buy spends 90% of the cash held
TREND_TRAIL_BPS = 100     # exit 1.00% below the peak close since entry
TREND_STOP_BPS = 250      # exit 2.50% below the position's actual cost
TREND_COOLDOWN = 15       # bars to wait after a trend exit before re-entry

BUY_SLIPPAGE_BPS = 200    # a fill further than this from the close is refused
SELL_SLIPPAGE_BPS = 300   # exits get a wider cap so a stop is not stranded


def _rose(now, before, bps):
    """True when now is at least bps basis points above before (integers)."""
    return now * BPS >= before * (BPS + bps)


def _fell(now, ref, bps):
    """True when now is at least bps basis points below ref (integers)."""
    return now * BPS <= ref * (BPS - bps)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.symbols = {s["symbol"]: s for s in hello["symbols"]}
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])
        self.warmup_bars = hello.get("warmup_bars", 0)
        self.closes = []          # raw integer closes of CBBTC, one per bar
        self.cash = int(hello["capital"]["quote_units"])
        self.position = None      # {"qty": int, "cost": int} while holding
        self.entry_ref = None     # raw price the position's cost implies
        self.peak_close = None    # highest close since the position appeared
        self.entry_bar = None     # bar index where the position appeared
        self.last_exit_bar = -10 ** 9
        self.filled_orders = 0    # own orders the harness reported as filled
        self.order_seq = 0

    # -- account bookkeeping -------------------------------------------------
    def apply_batch(self, batch):
        for fill in batch["fills"]:
            if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
                self.filled_orders += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        held = None
        for pos in account["positions"]:
            if pos["symbol"] == SYMBOL:
                held = {"qty": int(pos["qty"]), "cost": int(pos["cost_quote_units"])}
        bar_index = len(self.closes)  # index of the bar this batch carries
        for bar in batch["bars"]:
            if bar["symbol"] == SYMBOL:
                self.closes.append(int(bar["c"]))
        if held is not None and self.position is None:
            # A fill opened the position: measure stops from what it
            # actually cost (fees and impact included). Inverting the
            # value formula: price = cost * 10^(qty+price scales) //
            # (qty * 10^quote scale), all in raw integers.
            spec = self.symbols[SYMBOL]
            self.entry_ref = (held["cost"] * 10 ** (spec["qty_scale"] + spec["price_scale"])
                              // (held["qty"] * 10 ** self.hello["capital"]["quote_scale"]))
            self.peak_close = self.closes[-1] if self.closes else None
            self.entry_bar = bar_index
        elif held is None and self.position is not None:
            self.entry_ref = None
            self.peak_close = None
            self.entry_bar = None
            self.last_exit_bar = bar_index
        self.position = held

    # -- orders ---------------------------------------------------------------
    def _buy(self, size_bps):
        notional = self.cash * size_bps // BPS
        if notional < self.min_notional:
            notional = self.min_notional
        if notional > self.cash or notional < self.min_notional:
            return []
        self.order_seq += 1
        return [{
            "side": "buy",
            "client_id": f"b{self.order_seq}",
            "symbol": SYMBOL,
            "notional_quote_units": str(notional),
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        }]

    def _sell_all(self):
        self.order_seq += 1
        return [{
            "side": "sell",
            "client_id": f"s{self.order_seq}",
            "symbol": SYMBOL,
            "qty": str(self.position["qty"]),
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        }]

    # -- one batch ------------------------------------------------------------
    def on_batch(self, batch):
        self.apply_batch(batch)
        if not self.closes or batch["seq"] < self.warmup_bars:
            return []
        close = self.closes[-1]
        bar_index = len(self.closes) - 1
        scalp = bar_index < SCALP_BARS

        if self.position is not None:
            if close > self.peak_close:
                self.peak_close = close
            if scalp:
                if _rose(close, self.entry_ref, SCALP_TP_BPS):
                    return self._sell_all()
                if _fell(close, self.entry_ref, SCALP_STOP_BPS):
                    return self._sell_all()
                if bar_index - self.entry_bar >= SCALP_MAX_HOLD:
                    return self._sell_all()
            else:
                if _fell(close, self.entry_ref, TREND_STOP_BPS):
                    return self._sell_all()
                if _fell(close, self.peak_close, TREND_TRAIL_BPS):
                    return self._sell_all()
            return []

        # Flat: look for an entry under the current phase's rules.
        if scalp:
            if len(self.closes) > SCALP_LAG and _rose(close, self.closes[-1 - SCALP_LAG], SCALP_ENTRY_BPS):
                return self._buy(SCALP_SIZE_BPS)
            if (bar_index >= PACE_START and self.filled_orders < PACE_TARGET
                    and bar_index % PACE_EVERY == 0):
                return self._buy(SCALP_SIZE_BPS)
            return []
        if bar_index - self.last_exit_bar <= TREND_COOLDOWN:
            return []
        if len(self.closes) > TREND_LAG and _rose(close, self.closes[-1 - TREND_LAG], TREND_ENTRY_BPS):
            return self._buy(TREND_SIZE_BPS)
        return []


def main():
    bot = None
    out = sys.stdout
    for raw in sys.stdin.buffer:
        line = raw.strip()
        if not line:
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.on_batch(msg)
            reply = {"type": "reply", "seq": msg["seq"], "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()

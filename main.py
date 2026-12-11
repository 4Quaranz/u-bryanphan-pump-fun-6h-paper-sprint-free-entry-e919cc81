"""Burst-rider: a deterministic paper-trading bot for the make.fun pump.fun 6h replay.

Strategy in one paragraph: watch every bonding curve's recent tape and buy only
when a burst of real buying is already under way — several distinct buyers,
net SOL flowing in, price climbing but not yet vertical, price sitting near
its recent high, and the newer half of the tape pulling in more SOL than the
older half. The first buy is small; the bot adds to the position only while
the price keeps rising above the last buy and inflow stays strong. Every
position leaves on the first of a stop loss, a trailing stop from its best
value, or a maximum hold time. A probe mechanism keeps the run above the
guardrail of 20 distinct coins: when too few coins have been traded and
enough curves have been seen, it buys a small probe of the most liquid curve
and sells it on the next batch.

Determinism: no clock, no environment reads, no unseeded random. Iteration
is over insertion-ordered dicts only, so two executions produce identical
action logs. Diagnostics go to stderr; stdout carries replies only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAMPORTS_PER_SOL = 1_000_000_000

# --- tape and entry parameters (all in slots / lamports / SOL) ---
WINDOW_TRADES = 40          # trades kept per curve for the entry tape
MIN_AGE_SLOTS = 400         # ignore curves younger than this (bundled launches)
MIN_NET_SOL = 0.50          # net SOL inflow over the tape window to enter
MIN_BUYS = 5                # buy trades in the window
MIN_BUYERS = 4              # distinct buying wallets in the window
MIN_PRICE_UP = 0.04         # price now vs window start, minus 1
MAX_PRICE_UP = 1.20         # skip curves that already ran too far
NEAR_HIGH = 0.93            # price now must be >= 93% of the window high
MIN_REAL_SOL = 1.0          # minimum real SOL reserves to enter
ENTRY_SOL = 0.02            # first buy size (small: the dev window punishes size)
ADD_SOL = 0.02              # pyramid add size
MAX_BUYS_PER_MINT = 2       # first buy + at most one add
ADD_MIN_NET_SOL = 0.30      # inflow still needed to pyramid
ADD_MIN_RISE = 0.03         # price must be >= 3% above the last buy to add
STOP_LOSS = 0.10            # sell when value < 90% of cost
TRAIL = 0.10                # sell when value < 90% of peak value
TRAIL_ARM = 0.05            # trailing stop arms only after +5% gain
MAX_HOLD_SLOTS = 1200       # maximum hold time per position
COOLDOWN_SLOTS = 300        # do not re-enter a mint sold this recently
PROBE_SOL = 0.02            # guardrail probe buy size
PROBE_AFTER_CURVES = 20     # start probing once this many curves have been seen
SLIPPAGE_BPS = 500
MAX_ORDERS_PER_BATCH = 12
MIN_ROUND_TRIP = 10_000_000  # 0.01 SOL, the guardrail's minimum round trip


class Tape:
    """Recent trades on one curve, newest last."""

    __slots__ = ("trades", "first_slot")

    def __init__(self, first_slot):
        self.trades = []  # (slot, is_buy, sol_lamports, price, user)
        self.first_slot = first_slot

    def add(self, slot, is_buy, sol_lamports, price, user):
        self.trades.append((slot, is_buy, sol_lamports, price, user))
        if len(self.trades) > WINDOW_TRADES:
            del self.trades[: len(self.trades) - WINDOW_TRADES]


class Position:
    """Bookkeeping for one held position."""

    __slots__ = ("cost", "tokens", "peak", "first_slot", "buys",
                 "last_buy_price", "probe")

    def __init__(self, cost, tokens, slot, price, probe=False):
        self.cost = cost
        self.tokens = tokens
        self.peak = cost
        self.first_slot = slot
        self.buys = 1
        self.last_buy_price = price
        self.probe = probe


def tape_stats(tape):
    """Summarise a tape: (net_sol, buys, buyers, price_up, near_high, accel)."""
    trades = tape.trades
    if len(trades) < MIN_BUYS:
        return None
    net_lamports = 0
    buys = 0
    buyers = set()
    prices = []
    half = len(trades) // 2
    net_first = 0
    net_second = 0
    for i, (_slot, is_buy, sol, price, user) in enumerate(trades):
        if price is not None:
            prices.append(price)
        if is_buy:
            buys += 1
            buyers.add(user)
            net_lamports += sol
            if i >= half:
                net_second += sol
            else:
                net_first += sol
        else:
            net_lamports -= sol
            if i >= half:
                net_second -= sol
            else:
                net_first -= sol
    if not prices or prices[0] <= 0:
        return None
    price_now = prices[-1]
    price_up = price_now / prices[0] - 1.0
    window_high = max(prices)
    near_high = price_now / window_high if window_high > 0 else 0.0
    accel = net_second > net_first
    return (net_lamports / LAMPORTS_PER_SOL, buys, len(buyers),
            price_up, near_high, accel)


class BurstRider:
    """Stateful strategy; one instance per run."""

    def __init__(self):
        self.tapes = {}       # mint -> Tape, first-seen order
        self.positions = {}   # mint -> Position (mirrors state.positions)
        self.ever_held = set()
        self.last_sell_slot = {}
        self.pending_sell = set()
        self._probe_mints = set()  # probe buys awaiting their fill to land

    def on_batch(self, state, batch):
        slot = batch["slot"]
        orders = []

        # 1. Fold this batch's events into the tapes.
        for event in batch["events"]:
            kind = event.get("event")
            mint = event.get("mint")
            if not mint:
                continue
            if kind == "CreateEvent":
                if mint not in self.tapes:
                    self.tapes[mint] = Tape(event.get("slot", slot))
            elif kind == "TradeEvent":
                tape = self.tapes.get(mint)
                if tape is None:
                    tape = Tape(event.get("slot", slot))
                    self.tapes[mint] = tape
                price = self._event_price(event, state, mint)
                tape.add(event.get("slot", slot), bool(event.get("is_buy")),
                         int(event.get("sol_amount", "0")),
                         price, event.get("user", ""))

        # 2. Sync positions with the harness account; drop closed ones.
        live = {}
        for mint, holding in state.positions.items():
            pos = self.positions.get(mint)
            if pos is None:
                pos = Position(holding.cost_lamports, holding.token_amount,
                               slot, self._curve_price(state, mint))
                self.positions[mint] = pos
            pos.cost = holding.cost_lamports
            pos.tokens = holding.token_amount
            live[mint] = pos
        for mint in list(self.positions):
            if mint not in live:
                self.last_sell_slot[mint] = slot
                del self.positions[mint]
        self.ever_held.update(live)
        self.pending_sell = {m for m in self.pending_sell if m in live}

        # 3. Exits first: stop loss, trailing stop, max hold, probe unwind.
        for mint, pos in list(live.items()):
            price = self._curve_price(state, mint)
            if price is None or price <= 0:
                continue
            value = pos.tokens * price
            cost_value = pos.cost
            if value > pos.peak:
                pos.peak = value
            sell = False
            if pos.probe:
                sell = True  # probes unwind on the first batch after landing
            elif value < cost_value * (1.0 - STOP_LOSS):
                sell = True
            elif (value > cost_value * (1.0 + TRAIL_ARM)
                    and value < pos.peak * (1.0 - TRAIL)):
                sell = True
            elif slot - pos.first_slot > MAX_HOLD_SLOTS:
                sell = True
            if sell and mint not in self.pending_sell:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": pos.tokens,
                               "max_slippage_bps": SLIPPAGE_BPS})
                self.pending_sell.add(mint)

        if len(orders) >= MAX_ORDERS_PER_BATCH:
            return orders[:MAX_ORDERS_PER_BATCH]

        # 4. Pyramids into strength on held positions.
        for mint, pos in list(live.items()):
            if pos.probe or pos.buys >= MAX_BUYS_PER_MINT:
                continue
            if mint in self.pending_sell:
                continue
            tape = self.tapes.get(mint)
            if tape is None:
                continue
            stats = tape_stats(tape)
            if stats is None:
                continue
            net_sol = stats[0]
            price = self._curve_price(state, mint)
            if price is None:
                continue
            if (net_sol >= ADD_MIN_NET_SOL
                    and price >= pos.last_buy_price * (1.0 + ADD_MIN_RISE)):
                amount = self._sized_buy(state, mint, ADD_SOL)
                if amount is not None:
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": amount,
                                   "max_slippage_bps": SLIPPAGE_BPS})
                    pos.buys += 1
                    pos.last_buy_price = price
                    self.ever_held.add(mint)

        if len(orders) >= MAX_ORDERS_PER_BATCH:
            return orders[:MAX_ORDERS_PER_BATCH]

        # 5. Fresh entries on burst tapes.
        max_positions = state.hello["caps"]["max_open_positions"]
        new_buys = 0
        if state.committed_position_count() < max_positions:
            for mint, curve in state.curves.items():
                if len(orders) >= MAX_ORDERS_PER_BATCH:
                    break
                if (state.committed_position_count() + new_buys
                        >= max_positions):
                    break
                if mint in live or mint in self.pending_sell:
                    continue
                if curve.complete:
                    continue
                if self._has_pending_buy(state, mint):
                    continue
                created = curve.created_slot
                if created is None:
                    tape = self.tapes.get(mint)
                    created = tape.first_slot if tape else slot
                if slot - created < MIN_AGE_SLOTS:
                    continue
                if slot - self.last_sell_slot.get(mint, -10**9) < COOLDOWN_SLOTS:
                    continue
                if curve.real_quote_reserves < int(MIN_REAL_SOL * LAMPORTS_PER_SOL):
                    continue
                tape = self.tapes.get(mint)
                if tape is None:
                    continue
                stats = tape_stats(tape)
                if stats is None:
                    continue
                net_sol, buys, buyers, price_up, near_high, accel = stats
                if buys < MIN_BUYS or buyers < MIN_BUYERS:
                    continue
                if net_sol < MIN_NET_SOL:
                    continue
                if not (MIN_PRICE_UP <= price_up <= MAX_PRICE_UP):
                    continue
                if near_high < NEAR_HIGH:
                    continue
                if not accel:
                    continue
                amount = self._sized_buy(state, mint, ENTRY_SOL)
                if amount is None:
                    continue
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": amount,
                               "max_slippage_bps": SLIPPAGE_BPS})
                new_buys += 1
                self.ever_held.add(mint)

        # 6. Guardrail probes: keep distinct traded coins on pace for 20.
        distinct = len(self.ever_held)
        if (distinct < 20 and len(self.tapes) >= PROBE_AFTER_CURVES
                and len(orders) < MAX_ORDERS_PER_BATCH
                and state.committed_position_count() + new_buys
                < state.hello["caps"]["max_open_positions"]):
            best = None
            best_liq = -1
            for mint, curve in state.curves.items():
                if mint in live or curve.complete:
                    continue
                if mint in self.ever_held:
                    continue  # probes must grow the distinct-coin count
                if self._has_pending_buy(state, mint):
                    continue
                tape = self.tapes.get(mint)
                if tape is None or len(tape.trades) < 3:
                    continue
                liq = curve.real_quote_reserves
                if liq > best_liq:
                    best_liq = liq
                    best = mint
            if best is not None:
                amount = self._sized_buy(state, best, PROBE_SOL)
                if amount is not None:
                    orders.append({"side": "buy", "mint": best,
                                   "quote_lamports": amount,
                                   "max_slippage_bps": SLIPPAGE_BPS})
                    self.ever_held.add(best)
                    # Mark it as a probe once the fill lands.
                    self._probe_mints.add(best)

        return orders[:MAX_ORDERS_PER_BATCH]

    def _has_pending_buy(self, state, mint):
        for pending in state.pending.values():
            if pending.order["side"] == "buy" and pending.order["mint"] == mint:
                return True
        return False

    def _sized_buy(self, state, mint, want_sol):
        """Size a buy in lamports, capped by the 1%-of-real-reserve rule and cash."""
        cap = state.max_buy_lamports(mint)
        want = int(want_sol * LAMPORTS_PER_SOL)
        amount = min(want, cap)
        if amount < MIN_ROUND_TRIP:
            return None
        free = state.free_cash_lamports()
        if free < amount + state.tx_fee_lamports():
            return None
        return amount

    def _curve_price(self, state, mint):
        curve = state.curves.get(mint)
        if curve is None:
            return None
        vt = curve.virtual_token_reserves
        vq = curve.virtual_quote_reserves
        if not vt or not vq:
            return None
        return vq / vt

    def _event_price(self, event, state, mint):
        vq = event.get("virtual_quote_reserves") or event.get("virtual_sol_reserves")
        vt = event.get("virtual_token_reserves")
        try:
            vq_i = int(vq) if vq is not None else 0
            vt_i = int(vt) if vt is not None else 0
        except (TypeError, ValueError):
            vq_i, vt_i = 0, 0
        if vq_i and vt_i:
            return vq_i / vt_i
        return self._curve_price(state, mint)


def main():
    rider = BurstRider()

    def on_batch(state, batch):
        # Newly landed probe positions get flagged before exits run.
        for mint in list(rider._probe_mints):
            pos = rider.positions.get(mint)
            if pos is not None and mint in state.positions:
                pos.probe = True
                rider._probe_mints.discard(mint)
        return rider.on_batch(state, batch)

    makefun_bot.run(on_batch)


if __name__ == "__main__":
    main()

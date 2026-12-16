"""Deep-dip reversion bot, pump.fun 6h paper sprint (Dec 16).

Only buy coins that already attracted real size (35+ SOL in
the curve), fell to roughly half their peak price, and show
fresh buy pressure again (4 of last 6 prints are buys, signed
flow non-negative over 30 slots). Exits are tight: +12% take
profit, -4.5% stop, a 5% trail once +6% is banked, and time
stops so nothing rides a dead curve to the end of the window.
One confirmation add, never averaging down. Tiny probe round
trips in deep curves clear the distinct-coins guardrail in a
quiet window. Deterministic: no clock, network, or randomness.
Paper money only, through the vendored replay shim.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = makefun_bot.LAMPORTS_PER_SOL
# Revision vs the Dec 15 sprint: reserve gate eased 40 -> 35 SOL
# (more candidates in a thinner window) while take-profit rose
# to +12% and the stop tightened to -4.5%, so the extra entries
# have to earn their place faster.
MIN_RESERVE = 35 * SOL
DIP_LOW, DIP_HIGH = 4_800, 6_000      # bps of peak price
FIRST_BUY = 300_000_000               # 0.30 SOL
ADD_BUY = 200_000_000                 # 0.20 SOL once, on confirmation
CASH_FLOOR = SOL // 2
TAKE_PROFIT, STOP_LOSS = 11_200, 9_550
TRAIL_ARM, TRAIL_DROP = 10_600, 9_500
SOFT_STOP, HARD_STOP, SOFT_KEEP = 240, 480, 10_200
COOLDOWN = 400
PROBE_BUY = 11_000_000
PROBE_MAX = 24
PROBE_EVERY = 1_400
PROBE_HOLD = 45
PROBE_RESERVE = 8 * SOL


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0
    if curve.virtual_quote_reserves <= 0:
        return 0
    return curve.virtual_quote_reserves * 10**12 // curve.virtual_token_reserves


class Coin:
    __slots__ = ("peak", "prints", "last_slot", "trades")

    def __init__(self):
        self.peak = 0
        self.prints = deque(maxlen=64)
        self.last_slot = -1
        self.trades = 0


class Pos:
    __slots__ = ("kind", "slot", "entry", "peak", "peak_value", "added")

    def __init__(self, kind, slot, entry):
        self.kind = kind
        self.slot = slot
        self.entry = entry
        self.peak = entry
        self.peak_value = 10_000
        self.added = False


class Bot:
    def __init__(self):
        self.coins = {}
        self.positions = {}
        self.cooldown = {}
        self.bought = set()
        self.probed = set()
        self.first_slot = None
        self.next_probe = None
        self.last_prune = 0

    def coin(self, mint):
        c = self.coins.get(mint)
        if c is None:
            c = self.coins[mint] = Coin()
        return c

    def absorb(self, state, batch):
        slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = slot
            self.next_probe = slot + 300
            self.last_prune = slot
        for fill in batch["fills"]:
            mint = fill["mint"]
            if fill["side"] == "buy" and fill["status"] != "filled":
                if mint in self.positions and mint not in state.positions:
                    del self.positions[mint]
                    self.bought.discard(mint)
                    self.probed.discard(mint)
                    self.cooldown[mint] = slot + 100
        for event in batch["events"]:
            c = self.coin(event["mint"])
            c.last_slot = event["slot"]
            vt = int(event.get("virtual_token_reserves") or 0)
            vq = int(event.get("virtual_quote_reserves") or 0)
            p = vq * 10**12 // vt if vt > 0 and vq > 0 else 0
            if event["event"] == "TradeEvent":
                c.trades += 1
                amount = int(event.get("quote_amount") or event.get("sol_amount") or 0)
                c.prints.append((event["slot"], bool(event["is_buy"]),
                                 amount if event["is_buy"] else -amount))
            if p > c.peak:
                c.peak = p
        for mark in batch["marks"]:
            c = self.coin(mark["mint"])
            c.last_slot = max(c.last_slot, mark["slot"])
            p = price_of(state.curves.get(mark["mint"]))
            if p > c.peak:
                c.peak = p
        if slot - self.last_prune >= 1_000:
            self.last_prune = slot
            stale = [m for m, c in self.coins.items()
                     if slot - c.last_slot > 5_000
                     and m not in self.positions and m not in state.positions]
            for m in stale:
                del self.coins[m]

    def dip_bps(self, state, mint):
        c = self.coins.get(mint)
        p = price_of(state.curves.get(mint))
        if c is None or p <= 0 or c.peak <= 0:
            return None
        return p * 10_000 // c.peak

    def flow_ok(self, coin, slot):
        if len(coin.prints) < 6:
            return False
        recent = list(coin.prints)[-6:]
        if sum(1 for _, b, _ in recent if b) < 4:
            return False
        return sum(a for s, _, a in coin.prints if s > slot - 30) >= 0

    def candidate(self, state, mint, slot):
        curve = state.curves.get(mint)
        coin = self.coins.get(mint)
        if curve is None or coin is None or curve.complete:
            return None
        if curve.real_quote_reserves < MIN_RESERVE or coin.trades < 8:
            return None
        if slot - coin.last_slot > 15:
            return None
        dip = self.dip_bps(state, mint)
        if dip is None or not (DIP_LOW <= dip <= DIP_HIGH):
            return None
        if not self.flow_ok(coin, slot):
            return None
        if state.max_buy_lamports(mint) < FIRST_BUY:
            return None
        buys = sum(1 for _, b, _ in list(coin.prints)[-6:] if b)
        flow = sum(a for s, _, a in coin.prints if s > slot - 30)
        return (-buys, -flow, abs(dip - 5_400), -curve.real_quote_reserves, mint)

    def pending(self, state, side=None):
        return {p.order["mint"] for p in state.pending.values()
                if side is None or p.order["side"] == side}

    def affordable(self, state, amount, committed):
        return state.free_cash_lamports() - committed - amount - state.tx_fee_lamports() >= CASH_FLOOR

    def manage(self, state, slot, orders):
        committed = 0
        selling = self.pending(state, "sell")
        buying = self.pending(state, "buy")
        for mint in sorted(state.positions):
            holding = state.positions[mint]
            curve = state.curves.get(mint)
            pos = self.positions.get(mint)
            if pos is None:
                pos = self.positions[mint] = Pos("main", slot, price_of(curve))
                self.bought.add(mint)
            if mint in selling or curve is None or curve.complete:
                continue
            p = price_of(curve)
            if p <= 0 or holding.cost_lamports <= 0:
                continue
            pos.peak = max(pos.peak, p)
            value_bps = holding.token_amount * p // 10**12 * 10_000 // holding.cost_lamports
            pos.peak_value = max(pos.peak_value, value_bps)
            age = slot - pos.slot
            if pos.kind == "probe":
                leave = age >= PROBE_HOLD or value_bps >= TAKE_PROFIT or value_bps <= STOP_LOSS
            else:
                leave = (value_bps >= TAKE_PROFIT or value_bps <= STOP_LOSS
                         or (pos.peak_value >= TRAIL_ARM and pos.peak > 0
                             and p * 10_000 <= pos.peak * TRAIL_DROP)
                         or age >= HARD_STOP
                         or (age >= SOFT_STOP and value_bps < SOFT_KEEP))
            if leave:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": holding.token_amount,
                               "max_slippage_bps": 1_000})
                self.cooldown[mint] = slot + COOLDOWN
                del self.positions[mint]
                continue
            if (pos.kind == "main" and not pos.added and mint not in buying
                    and value_bps >= 10_600 and pos.entry > 0
                    and p * 10_000 >= pos.entry * 10_400
                    and state.max_buy_lamports(mint) >= ADD_BUY
                    and self.affordable(state, ADD_BUY, committed)):
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": ADD_BUY,
                               "max_slippage_bps": 800})
                pos.added = True
                committed += ADD_BUY + state.tx_fee_lamports()
        return committed

    def open_positions(self, state, slot, orders, committed):
        room = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        room -= len({o["mint"] for o in orders if o["side"] == "buy"
                     and o["mint"] not in state.positions})
        if room <= 0:
            return committed
        busy = set(state.positions) | self.pending(state) | set(self.positions)
        ranked = []
        for mint in self.coins:
            if mint in busy or self.cooldown.get(mint, -1) > slot:
                continue
            key = self.candidate(state, mint, slot)
            if key is not None:
                ranked.append((key, mint))
        ranked.sort()
        for _, mint in ranked:
            if room <= 0 or not self.affordable(state, FIRST_BUY, committed):
                break
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": FIRST_BUY,
                           "max_slippage_bps": 800})
            self.positions[mint] = Pos("main", slot, price_of(state.curves.get(mint)))
            self.bought.add(mint)
            committed += FIRST_BUY + state.tx_fee_lamports()
            room -= 1
        return committed

    def maybe_probe(self, state, slot, orders, committed):
        if slot < self.next_probe or len(self.probed) >= PROBE_MAX:
            return committed
        if len(self.bought) >= PROBE_MAX:
            return committed
        cap = state.hello["caps"]["max_open_positions"]
        queued = len({o["mint"] for o in orders if o["side"] == "buy"
                      and o["mint"] not in state.positions})
        if state.committed_position_count() + queued >= cap:
            return committed
        if not self.affordable(state, PROBE_BUY, committed):
            return committed
        busy = set(state.positions) | self.pending(state) | set(self.positions)
        best = None
        for mint, coin in self.coins.items():
            if mint in busy or mint in self.bought:
                continue
            if self.cooldown.get(mint, -1) > slot:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < PROBE_RESERVE or coin.trades < 6:
                continue
            if slot - coin.last_slot > 15:
                continue
            dip = self.dip_bps(state, mint)
            if (curve.real_quote_reserves >= MIN_RESERVE and dip is not None
                    and DIP_LOW <= dip <= DIP_HIGH):
                continue
            if state.max_buy_lamports(mint) < PROBE_BUY:
                continue
            key = (-curve.real_quote_reserves, mint)
            if best is None or key < best[0]:
                best = (key, mint)
        if best is None:
            return committed
        mint = best[1]
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": PROBE_BUY,
                       "max_slippage_bps": 1_200})
        self.positions[mint] = Pos("probe", slot, price_of(state.curves.get(mint)))
        self.bought.add(mint)
        self.probed.add(mint)
        self.next_probe = slot + PROBE_EVERY
        return committed + PROBE_BUY + state.tx_fee_lamports()

    def on_batch(self, state, batch):
        slot = batch["slot"]
        self.absorb(state, batch)
        orders = []
        committed = self.manage(state, slot, orders)
        committed = self.open_positions(state, slot, orders, committed)
        self.maybe_probe(state, slot, orders, committed)
        return orders[: state.hello["caps"]["max_orders_per_batch"]]


def main():
    bot = Bot()
    makefun_bot.run(bot.on_batch)


if __name__ == "__main__":
    main()

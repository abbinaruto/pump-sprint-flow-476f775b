#!/usr/bin/env python3
"""Confirmed-flow momentum scalper for pumpfun-replay/v2 (paper only).

Thesis: in a 6h window most new curves die; the ones that run show it early
as many distinct buyers, buy flow dwarfing sell flow, and at least one
whale-sized print while the curve still holds modest real SOL. We buy only
that confirmation (never the create itself, never a late vertical), size
small against the 10 SOL paper bankroll, bank half into strength, trail
the rest, and cut losers fast. A pace filler with relaxed triggers keeps
the 20-coin round-trip guardrail reachable in a quiet window.
Deterministic: no clock, no randomness, sorted candidate order.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL
MIN_REAL = int(1.5 * SOL)      # cap (1% of real) must allow a real ticket
MAX_REAL = int(32 * SOL)       # avoid late/graduation churn
MIN_TRADES = 8
MIN_BUYERS = 5
FLOW_RATIO = 2.2               # decayed buy flow vs sell flow
MIN_MULT = 1.12                # already moving vs first seen price
MAX_MULT = 4.0                 # later than this is chasing a top
WHALE_SOL = 0.8                # a single buy this big is a tell
WHALE_WINDOW = 600             # slots (~4 min) the tell stays fresh
MAX_AGE = 42000                # slots since create (~4.7h of the 6h)
BASE_TICKET = 0.045            # SOL at score 1.0
MAX_TICKET = 0.10
FILLER_TICKET = 0.025
TARGET_TRIPS = 28              # guardrail is 20; aim above it
FILLER_AFTER = 9000            # slots elapsed before pacing kicks in
BANK_HALF_AT = 1.30            # +30%: sell half
HARD_TAKE_AT = 1.75            # +75%: sell everything
TRAIL_ARM = 1.25               # trailing stop arms at +25%
TRAIL_GAP = 0.88               # exit 12% below peak once armed
STOP_AT = 0.82                 # -18%: cut
STALE_SLOTS = 7000             # ~47 min without progress: leave
COOLDOWN = 2500
MAX_ENTRIES_PER_MINT = 2
BUY_SLIPPAGE_BPS = 2500
SELL_SLIPPAGE_BPS = 3500


class Coin:
    __slots__ = ("first_price", "peak_price", "created_slot", "last_slot",
                 "trades", "buyers", "buy_flow", "sell_flow", "flow_slot",
                 "whale_slot", "entries", "cooldown_until", "complete")

    def __init__(self, slot):
        self.first_price = 0.0
        self.peak_price = 0.0
        self.created_slot = slot
        self.last_slot = slot
        self.trades = 0
        self.buyers = set()
        self.buy_flow = 0.0
        self.sell_flow = 0.0
        self.flow_slot = slot
        self.whale_slot = -10**9
        self.entries = 0
        self.cooldown_until = -1
        self.complete = False


class Held:
    __slots__ = ("entry_price", "peak_price", "since_slot", "banked", "filler")

    def __init__(self, price, slot, filler):
        self.entry_price = price
        self.peak_price = price
        self.since_slot = slot
        self.banked = False
        self.filler = filler


coins = {}
held = {}
pending_buy = {}    # mint -> (decision_price, filler)
pending_sell = set()
completed_trips = set()
first_slot = -1


def price_of(curve):
    if curve is None or curve.virtual_token_reserves == 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def decay(coin, slot):
    gap = slot - coin.flow_slot
    if gap > 0:
        factor = 0.5 ** (gap / 750.0)  # ~5 min half-life
        coin.buy_flow *= factor
        coin.sell_flow *= factor
        coin.flow_slot = slot


def observe(state, batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(e.get("slot", slot))
            coins[mint] = coin
        curve = state.curves.get(mint)
        price = price_of(curve)
        if price > 0:
            if coin.first_price == 0.0:
                coin.first_price = price
            coin.peak_price = max(coin.peak_price, price)
        coin.last_slot = slot
        if e["event"] == "TradeEvent":
            coin.trades += 1
            decay(coin, slot)
            amount = int(e.get("sol_amount", 0)) / SOL
            if e.get("is_buy"):
                coin.buy_flow += amount
                user = e.get("user")
                if user:
                    coin.buyers.add(user)
                if amount >= WHALE_SOL:
                    coin.whale_slot = slot
            else:
                coin.sell_flow += amount
        elif e["event"] == "CompleteEvent":
            coin.complete = True
    # reconcile holdings with the account the harness reports
    for mint in list(held):
        if mint not in state.positions:
            completed_trips.add(mint)
            del held[mint]
    for mint, (price, filler) in list(pending_buy.items()):
        if mint in state.positions:
            held[mint] = Held(price, slot, filler)
            del pending_buy[mint]
        elif not any(p.order.get("mint") == mint and p.order["side"] == "buy"
                     for p in state.pending.values()):
            del pending_buy[mint]  # rejected or never filled
    for mint in list(pending_sell):
        if not any(p.order.get("mint") == mint and p.order["side"] == "sell"
                   for p in state.pending.values()):
            pending_sell.discard(mint)


def exit_orders(state, slot, budget):
    orders = []
    for mint in sorted(held):
        if len(orders) >= budget or mint in pending_sell:
            continue
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None or curve is None or curve.complete:
            continue
        h = held[mint]
        price = price_of(curve)
        if price <= 0 or h.entry_price <= 0:
            continue
        h.peak_price = max(h.peak_price, price)
        mult = price / h.entry_price
        coin = coins.get(mint)
        if coin is not None:
            decay(coin, slot)
        flow_dead = (coin is not None and coin.sell_flow > 3.0 * coin.buy_flow + 0.2
                     and mult < 1.10)
        sell_frac = 0.0
        if mult >= HARD_TAKE_AT or mult <= STOP_AT or flow_dead:
            sell_frac = 1.0
        elif h.peak_price / h.entry_price >= TRAIL_ARM and price <= h.peak_price * TRAIL_GAP:
            sell_frac = 1.0
        elif slot - h.since_slot >= STALE_SLOTS and mult < 1.05:
            sell_frac = 1.0
        elif mult >= BANK_HALF_AT and not h.banked:
            sell_frac = 0.5
            h.banked = True
        if sell_frac > 0:
            amount = int(pos.token_amount * sell_frac)
            if amount > 0:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                pending_sell.add(mint)
                if sell_frac == 1.0 and coin is not None:
                    coin.cooldown_until = slot + COOLDOWN
    return orders


def score_coin(coin, curve, slot):
    """Return (score, filler_ok) or None. Score ~1.0 is a standard entry."""
    if coin.complete or curve is None or curve.complete:
        return None
    real = curve.real_quote_reserves
    if real < MIN_REAL or real > MAX_REAL:
        return None
    if slot - coin.created_slot > MAX_AGE or slot < coin.cooldown_until:
        return None
    if coin.entries >= MAX_ENTRIES_PER_MINT or coin.first_price <= 0:
        return None
    price = price_of(curve)
    if price <= 0:
        return None
    mult = price / coin.first_price
    decay(coin, slot)
    whale_fresh = slot - coin.whale_slot <= WHALE_WINDOW
    flow_ok = coin.buy_flow >= FLOW_RATIO * coin.sell_flow + 0.25
    strong = (coin.trades >= MIN_TRADES and len(coin.buyers) >= MIN_BUYERS
              and MIN_MULT <= mult <= MAX_MULT and flow_ok
              and (whale_fresh or coin.buy_flow >= 1.2))
    if strong:
        score = 0.7 + 0.15 * min(len(coin.buyers), 20) / 20.0
        score += 0.3 if whale_fresh else 0.0
        score += 0.2 * min(coin.buy_flow, 3.0) / 3.0
        return score, False
    # relaxed filler: real curve, some activity, not already vertical
    if coin.trades >= 4 and mult <= 2.5 and coin.buy_flow >= coin.sell_flow:
        return 0.5, True
    return None


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot < 0:
        first_slot = slot
    observe(state, batch)
    caps = state.hello["caps"]
    budget = caps["max_orders_per_batch"]
    orders = exit_orders(state, slot, budget)
    elapsed = slot - first_slot
    trips_done = len(completed_trips) + len(held) + len(pending_buy)
    # pacing: expect trips roughly linearly over ~48000 slots of trading
    behind = elapsed >= FILLER_AFTER and trips_done < TARGET_TRIPS * elapsed / 48000.0
    slots_free = caps["max_open_positions"] - state.committed_position_count()
    if slots_free <= 0 or len(orders) >= budget:
        return orders
    candidates = []
    for mint, coin in coins.items():
        if mint in held or mint in pending_buy:
            continue
        scored = score_coin(coin, state.curves.get(mint), slot)
        if scored is None:
            continue
        score, is_filler = scored
        if is_filler and not behind:
            continue
        candidates.append((-score, mint, is_filler))
    candidates.sort()
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()
    for neg_score, mint, is_filler in candidates:
        if slots_free <= 0 or len(orders) >= budget:
            break
        # keep one slot open for a strong signal unless we are behind pace
        if is_filler and slots_free <= 1 and not behind:
            continue
        cap = state.max_buy_lamports(mint)
        ticket_sol = FILLER_TICKET if is_filler else min(
            MAX_TICKET, BASE_TICKET * (-neg_score))
        amount = min(cap, int(ticket_sol * SOL))
        if amount < int(0.021 * SOL) or free < amount + tx:
            continue
        price = price_of(state.curves.get(mint))
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        pending_buy[mint] = (price, is_filler)
        coins[mint].entries += 1
        free -= amount + tx
        slots_free -= 1
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)

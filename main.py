"""Deterministic pump.fun paper trading bot for agent-fun/replay/v2.

Capital preservation first, momentum second. The bot does not chase a
coin that has already verticalised: on a bonding curve that move is
mostly gone by the time a two slot latency order lands, and the round
trip fees need a real move just to break even. Instead it waits for an
established, liquid coin whose price is still roughly flat over the last
couple of minutes while net buying in the last minute is large relative
to its real SOL reserve and sellers are a small share of flow. That is
accumulation arriving before the price has fully reacted.

Exits are fast and mechanical: a fixed stop, a fixed take profit, a
trailing stop once a trade is working, a flow reversal exit, and time
exits. Positions are small, at most five open, most of the 10 SOL paper
stack stays in cash, and each coin is traded once until the distinct
coin guardrail is comfortably covered. A smaller, looser tier only
unlocks if distinct round trips fall behind schedule, so the minimum
bar is met without betting the stack on weak signals.

No network, no clock, no randomness: every decision is a pure function
of the batches seen, so two executions produce identical orders.
"""

import bisect
import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

SOL = 1_000_000_000

# Risk caps.
MAX_POSITION_LAMPORTS = 400_000_000          # 0.40 SOL main tier
RELAXED_POSITION_LAMPORTS = 32_000_000     # 0.12 SOL guardrail tier
MIN_POSITION_LAMPORTS = 12_000_000           # 0.025 SOL, above the 0.01 round trip floor
MAX_DEPLOYED_FRACTION = 0.24                 # of starting capital, all positions
RESERVE_USE_FRACTION = 0.009                 # under the 1 percent of real reserve cap

# Entry filters, main tier.
MIN_REAL_RESERVE = 1_200_000_000
MAX_REAL_RESERVE = 60 * SOL
ESTABLISHED_AGE_SLOTS = 2_500                # created this long ago, or unknown creation
OBSERVED_SLOTS = 350                         # unknown creation: watch it this long first
MIN_TRADES = 12
FLOW_WINDOW = 160                            # slots, roughly 64 seconds
PRICE_WINDOW = 320                           # slots, roughly 128 seconds
MIN_PRICE_RISE = -0.05                       # flat, not falling, not vertical
MAX_PRICE_RISE = 0.15
MAX_LAST_RISE = 0.10                         # last 25 slots must not be a spike
MIN_NET_FLOW_FRACTION = 0.03                # net buy SOL in window over real reserve
MAX_SELL_SHARE = 0.35
MIN_BUYERS = 3

# Guardrail tier: looser signal, much smaller size.
RELAXED_MIN_NET_FLOW = 0.0
RELAXED_MAX_SELL_SHARE = 0.55
RELAXED_MIN_RISE = -0.12
RELAXED_MAX_RISE = 0.25
RELAXED_MIN_BUYERS = 2

# Exit rules, ratios of estimated net exit value over cost.
STOP_LOSS = 0.92
TAKE_PROFIT = 1.60
TRAIL_ARM = 1.12
TRAIL_DROP = 0.90
SOFT_TIME_SLOTS = 450                        # about 3.3 minutes: leave if not working
HARD_TIME_SLOTS = 1_800                      # about 10 minutes: leave regardless
FLOW_EXIT_FRACTION = 0.045

EXPECTED_WINDOW_SLOTS = 54_000               # six hours at about 0.4s per slot
STOP_ENTRY_SLOTS = 50_500
FLATTEN_SLOTS = 52_800
GUARDRAIL_DISTINCT = 20
DISTINCT_COMFORT = 26                        # repeats allowed only past this


def _int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class Coin:
    __slots__ = ("first_slot", "created_slot", "price_slots", "prices",
                 "flows", "buyers", "last_trade_slot", "trades_seen")

    def __init__(self, slot):
        self.first_slot = slot
        self.created_slot = None
        self.price_slots = []
        self.prices = []
        self.flows = deque()       # (slot, signed quote lamports, is_buy)
        self.buyers = deque()      # (slot, user)
        self.last_trade_slot = slot
        self.trades_seen = 0


class Bot:
    def __init__(self):
        self.coins = {}
        self.held = {}              # mint -> {"entry_slot", "peak"}
        self.traded_mints = set()   # bought at least once
        self.attempted_mints = set()
        self.start_slot = None
        self.capital = 10 * SOL
        self.pending_buys = set()
        self.pending_sells = set()
        self.last_cleanup = 0

    # ---------- bookkeeping ----------

    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(slot)
            self.coins[mint] = c
        return c

    def ingest(self, state, batch):
        """Fold events into local history. Returns mints traded this batch."""
        slot = _int(batch.get("slot"), state.slot)
        if self.start_slot is None:
            self.start_slot = slot
            capital = (state.hello.get("capital") or {}).get("lamports")
            self.capital = max(1, _int(capital, 10 * SOL))
        touched = []
        seen = set()
        for event in batch.get("events") or []:
            if not isinstance(event, dict):
                continue
            mint = event.get("mint")
            if not isinstance(mint, str):
                continue
            eslot = _int(event.get("slot"), slot)
            c = self.coin(mint, eslot)
            kind = event.get("event")
            if kind == "CreateEvent":
                c.created_slot = eslot
            elif kind == "TradeEvent":
                c.last_trade_slot = eslot
                c.trades_seen += 1
                amount = _int(event.get("quote_amount") or event.get("sol_amount"))
                is_buy = bool(event.get("is_buy"))
                c.flows.append((eslot, amount if is_buy else -amount, is_buy))
                user = event.get("user")
                if is_buy and isinstance(user, str):
                    c.buyers.append((eslot, user))
                vq = _int(event.get("virtual_quote_reserves") or event.get("virtual_sol_reserves"))
                vt = _int(event.get("virtual_token_reserves"))
                if vq > 0 and vt > 0:
                    c.price_slots.append(eslot)
                    c.prices.append(vq / vt)
                if mint not in seen:
                    seen.add(mint)
                    touched.append(mint)
        # Prune only what this batch touched, plus held coins.
        for mint in set(touched) | set(state.positions):
            c = self.coins.get(mint)
            if c is None:
                continue
            while c.flows and c.flows[0][0] < slot - FLOW_WINDOW:
                c.flows.popleft()
            while c.buyers and c.buyers[0][0] < slot - FLOW_WINDOW:
                c.buyers.popleft()
            cut = bisect.bisect_left(c.price_slots, slot - 2_000)
            if cut > 64:
                del c.price_slots[:cut]
                del c.prices[:cut]
        # Occasional cleanup so memory stays bounded over six hours.
        if slot - self.last_cleanup >= 4_000:
            self.last_cleanup = slot
            for mint in list(self.coins):
                c = self.coins[mint]
                if (mint not in state.positions and mint not in self.attempted_mints
                        and slot - c.last_trade_slot > 6_000):
                    del self.coins[mint]
        self.pending_buys = set()
        self.pending_sells = set()
        for pending in state.pending.values():
            order = pending.order or {}
            if order.get("side") == "buy":
                self.pending_buys.add(order.get("mint"))
            elif order.get("side") == "sell":
                self.pending_sells.add(order.get("mint"))
        for mint in list(self.held):
            if mint not in state.positions and mint not in self.pending_buys:
                del self.held[mint]
        for mint in state.positions:
            if mint not in self.held:
                self.held[mint] = {"entry_slot": slot, "peak": 1.0}
                self.traded_mints.add(mint)
        return touched

    # ---------- helpers ----------

    def price_at(self, c, target_slot):
        idx = bisect.bisect_right(c.price_slots, target_slot) - 1
        if idx < 0:
            return None
        return c.prices[idx]

    def flow_stats(self, c):
        net = 0
        gross = 0
        sells = 0
        for _slot, signed, is_buy in c.flows:
            net += signed
            gross += abs(signed)
            if not is_buy:
                sells += abs(signed)
        buyers = len({user for _slot, user in c.buyers})
        return net, gross, sells, buyers

    def exit_value_ratio(self, state, mint):
        holding = state.positions.get(mint)
        curve = state.curves.get(mint)
        if holding is None or curve is None:
            return None
        vt = curve.virtual_token_reserves
        vq = curve.virtual_quote_reserves
        tokens = holding.token_amount
        cost = holding.cost_lamports
        if vt <= 0 or vq <= 0 or tokens <= 0 or cost <= 0:
            return None
        gross = vq * tokens / (vt + tokens)
        fees = state.hello.get("fees") or {}
        fee_bps = _int(fees.get("protocol_bps_fallback"), 95) + _int(fees.get("creator_bps_fallback"), 30)
        net = gross * (1.0 - fee_bps / 10_000.0) - state.tx_fee_lamports()
        return net / cost

    def deployed(self, state):
        total = sum(h.cost_lamports for h in state.positions.values())
        for pending in state.pending.values():
            if (pending.order or {}).get("side") == "buy":
                total += _int(pending.order.get("quote_lamports"))
        return total

    # ---------- exits ----------

    def sell_orders(self, state, slot, elapsed):
        orders = []
        for mint in sorted(state.positions):
            if mint in self.pending_sells:
                continue
            curve = state.curves.get(mint)
            if curve is not None and curve.complete:
                continue
            ratio = self.exit_value_ratio(state, mint)
            info = self.held.get(mint)
            if info is None:
                info = {"entry_slot": slot, "peak": 1.0}
                self.held[mint] = info
            if ratio is not None and ratio > info["peak"]:
                info["peak"] = ratio
            age = slot - info["entry_slot"]
            reason = False
            if elapsed >= FLATTEN_SLOTS:
                reason = True
            elif ratio is not None and ratio <= STOP_LOSS:
                reason = True
            elif ratio is not None and ratio >= TAKE_PROFIT:
                reason = True
            elif ratio is not None and info["peak"] >= TRAIL_ARM and ratio <= info["peak"] * TRAIL_DROP:
                reason = True
            elif age >= HARD_TIME_SLOTS:
                reason = True
            elif age >= SOFT_TIME_SLOTS and (ratio is None or ratio < 1.00):
                reason = True
            elif age >= 100 and curve is not None and curve.real_quote_reserves > 0:
                c = self.coins.get(mint)
                if c is not None:
                    net, _gross, _sells, _buyers = self.flow_stats(c)
                    if net < -FLOW_EXIT_FRACTION * curve.real_quote_reserves:
                        reason = True
            if reason:
                orders.append({
                    "side": "sell",
                    "mint": mint,
                    "token_amount": state.positions[mint].token_amount,
                    "max_slippage_bps": 1500,
                })
        return orders

    # ---------- entries ----------

    def entry_score(self, state, mint, slot, mode):
        curve = state.curves.get(mint)
        c = self.coins.get(mint)
        if curve is None or c is None or curve.complete:
            return None
        real = curve.real_quote_reserves
        if real < MIN_REAL_RESERVE or real > MAX_REAL_RESERVE:
            return None
        if mode == 0:
            if real < 3 * SOL:
                return None
            if c.created_slot is not None:
                if slot - c.created_slot < ESTABLISHED_AGE_SLOTS:
                    return None
            elif slot - c.first_slot < OBSERVED_SLOTS:
                return None
        else:
            # Breakout and guardrail tiers may trade younger coins, but
            # never a coin in its first minute.
            born = c.created_slot if c.created_slot is not None else c.first_slot
            if slot - born < 120:
                return None
            if mode == 1 and not (10 * SOL <= real <= 55 * SOL):
                return None
        if c.trades_seen < MIN_TRADES or curve.trades < MIN_TRADES:
            # curve.trades counts shim seen trades; either counter is fine.
            if max(c.trades_seen, curve.trades) < MIN_TRADES:
                return None
        if slot - c.last_trade_slot > 40:
            return None
        if curve.virtual_token_reserves <= 0 or curve.virtual_quote_reserves <= 0:
            return None
        price = curve.virtual_quote_reserves / curve.virtual_token_reserves
        past = self.price_at(c, slot - PRICE_WINDOW)
        if past is None or past <= 0:
            return None
        rise = price / past - 1.0
        recent = self.price_at(c, slot - 25)
        last_rise = (price / recent - 1.0) if recent else 0.0
        if last_rise < -0.06:
            return None
        if mode != 1 and last_rise > MAX_LAST_RISE:
            return None
        if mode == 1 and last_rise > 0.30:
            return None
        net, gross, sells, buyers = self.flow_stats(c)
        if gross <= 0:
            return None
        sell_share = sells / gross
        net_fraction = net / real
        if mode == 2:
            if not (RELAXED_MIN_RISE <= rise <= RELAXED_MAX_RISE):
                return None
            if net_fraction < RELAXED_MIN_NET_FLOW or sell_share > RELAXED_MAX_SELL_SHARE:
                return None
            if buyers < RELAXED_MIN_BUYERS:
                return None
        elif mode == 1:
            # Breakout lottery ticket: real reserve already deep, price
            # rising hard on heavy net buying. Small size, asymmetric exit.
            if not (0.15 <= rise <= 1.20):
                return None
            if net_fraction < 0.06 or sell_share > 0.35:
                return None
            if buyers < 5:
                return None
        else:
            if not (MIN_PRICE_RISE <= rise <= MAX_PRICE_RISE):
                return None
            if net_fraction < MIN_NET_FLOW_FRACTION or sell_share > MAX_SELL_SHARE:
                return None
            if buyers < MIN_BUYERS:
                return None
        score = net_fraction * 4.0 - sell_share * 0.4 - abs(rise) * 0.5
        score += min(real / (60 * SOL), 0.2)
        return score, net_fraction

    def buy_orders(self, state, slot, elapsed, touched, order_room):
        if elapsed >= STOP_ENTRY_SLOTS or order_room <= 0:
            return []
        max_open = _int((state.hello.get("caps") or {}).get("max_open_positions"), 5)
        room = min(max_open - state.committed_position_count(), order_room)
        if room <= 0:
            return []
        deployed_cap = int(self.capital * MAX_DEPLOYED_FRACTION)
        deployed_now = self.deployed(state)
        if deployed_now >= deployed_cap:
            return []
        # Distinct guardrail pacing: expect the 20 round trips spread over
        # the first three quarters of the window.
        expected = GUARDRAIL_DISTINCT * min(1.0, elapsed / (EXPECTED_WINDOW_SLOTS * 0.60))
        behind = len(self.traded_mints) < expected - 1 and elapsed > 2_500
        allow_repeat = len(self.traded_mints) >= DISTINCT_COMFORT
        candidates = []
        for mint in touched:
            if mint in state.positions or mint in self.pending_buys or mint in self.pending_sells:
                continue
            if mint in self.attempted_mints and not allow_repeat:
                continue
            try:
                got = self.entry_score(state, mint, slot, mode=0)
                tier = 0
                if got is None:
                    got = self.entry_score(state, mint, slot, mode=1)
                    tier = 1
                if got is None and behind:
                    got = self.entry_score(state, mint, slot, mode=2)
                    tier = 2
            except Exception:
                got, tier = None, 0
            if got is not None:
                candidates.append((tier, -got[0], mint, got[1]))
        candidates.sort()
        orders = []
        free_cash = state.free_cash_lamports()
        tx_fee = state.tx_fee_lamports()
        for tier, _neg_score, mint, net_fraction in candidates:
            if len(orders) >= room:
                break
            curve = state.curves[mint]
            cap = state.max_buy_lamports(mint)
            if tier == 0:
                # Size grows with flow strength: weak signals stay small,
                # only strong accumulation earns a full position.
                tier_cap = int(SOL * (0.05 + min(0.20, net_fraction * 1.6)))
                tier_cap = min(tier_cap, MAX_POSITION_LAMPORTS)
            elif tier == 1:
                tier_cap = 90_000_000
            else:
                tier_cap = RELAXED_POSITION_LAMPORTS
            size = int(min(tier_cap,
                           curve.real_quote_reserves * RESERVE_USE_FRACTION,
                           cap * 0.95 if cap else 0,
                           deployed_cap - deployed_now,
                           free_cash - tx_fee * 2))
            if size < MIN_POSITION_LAMPORTS:
                continue
            orders.append({
                "side": "buy",
                "mint": mint,
                "quote_lamports": size,
                "max_slippage_bps": 600,
            })
            self.attempted_mints.add(mint)
            free_cash -= size + tx_fee
            deployed_now += size
        return orders

    def on_batch(self, state, batch):
        try:
            touched = self.ingest(state, batch)
            slot = state.slot
            elapsed = slot - (self.start_slot or slot)
            max_orders = _int((state.hello.get("caps") or {}).get("max_orders_per_batch"), 16)
            sells = self.sell_orders(state, slot, elapsed)
            buys = self.buy_orders(state, slot, elapsed, touched, max_orders - len(sells))
            return (sells + buys)[:max_orders]
        except Exception:
            # Never crash the run over one odd batch. Same input still
            # gives the same empty reply, so determinism holds.
            return []


BOT = Bot()


def on_batch(state, batch):
    return BOT.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)

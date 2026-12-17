"""Selective launch-flip bot for the pump.fun 6h paper replay.

agent-fun/replay/v2, 10 SOL paper capital, ranked by net PnL, with a
guardrail of round trips of at least 0.01 SOL on at least 20 coins and
max drawdown at most 50%.

Why this shape: on the kit dev window the shipped momentum, sniper and
reversion pilots all lose heavily, because the 2-slot fill latency plus
roughly 1.25% curve fees per side erase chasing visible flow. The one
region that stayed positive across disjoint slices of that window was a
very selective launch entry: the creator commits at least 5 SOL in the
create slot, at most one other wallet has joined, nobody has sold yet,
and the curve already holds at least 6 SOL of real reserves. That is a
creator with skin in the game before a bundled crowd can dump, and a
wide buy slippage cap lets the fill land while the launch is still
moving instead of being rejected for chasing. Sizes are small against
the bankroll and always clipped by the harness cap of 1% of real
reserves. Exits are disciplined: a partial take-profit, a full
take-profit, a hard stop, a trailing stop once up, an immediate exit if
the creator sells, and a hard time exit. A pacing sleeve spends minimum
0.011 SOL probes on the deepest untouched curves so the 20-coin
guardrail is met with a buffer, and a realized-loss budget plus an
exposure cap stop new launch entries long before the drawdown limit.

Deterministic: no clock, no randomness, no I/O beyond the protocol.
Elapsed time comes from event block_time, part of the replay data.
Iteration is over insertion-ordered dicts and sorted mint lists only.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = 1_000_000_000
FEE_BPS = 125
BPS = 10_000
MIN_TRIP_LAMPORTS = 10_000_000

# Launch entry filter.
LAUNCH_MAX_AGE = 3            # slots since CreateEvent
LAUNCH_MIN_REAL_SOL = 6.0     # real reserves already in the curve
LAUNCH_MIN_DEV_SOL = 5.0      # creator buy inside the create slot
LAUNCH_MAX_OTHERS = 1         # distinct non-creator buyers so far
LAUNCH_STAKE_SOL = 0.4        # clipped by the 1%-of-reserves cap
LAUNCH_SLIP_BPS = 1000

# Exits.
TP1 = 0.12
TP1_PART = 0.3
TP2 = 0.20
STOP_LOSS = 0.12
TRAIL_ARM = 0.10
TRAIL = 0.06
MAX_HOLD = 200                # slots

# Risk budget.
MAX_SLEEVE_OPEN = 3
MAX_EXPOSURE_SOL = 0.3
LOSS_BUDGET_SOL = 0.24

# Guardrail pacing probes.
TARGET_TRIPS = 21
WINDOW_SECS = 21_600
PROBE_SOL = 0.011
PROBE_MIN_REAL_SOL = 12.0
PROBE_LATE_MIN_REAL_SOL = 3.0


class Coin:
    __slots__ = ("creator", "created", "dev_buy_sol", "others",
                 "dev_sold", "any_sell", "traded", "last_real_sol")

    def __init__(self):
        self.creator = None
        self.created = None
        self.dev_buy_sol = 0.0
        self.others = set()
        self.dev_sold = False
        self.any_sell = False
        self.traded = False
        self.last_real_sol = 0.0


class Held:
    __slots__ = ("kind", "opened", "peak", "took_tp1", "exiting",
                 "buy_filled", "buy_sol")

    def __init__(self, kind, opened):
        self.kind = kind
        self.opened = opened
        self.peak = 0.0
        self.took_tp1 = False
        self.exiting = False
        self.buy_filled = False
        self.buy_sol = 0.0


def liq_value(state, mint, tokens):
    """Liquidation value in lamports against current reserves, fees out."""
    curve = state.curves.get(mint)
    if curve is None or tokens <= 0:
        return 0
    vt = curve.virtual_token_reserves
    if vt + tokens == 0:
        return 0
    q = tokens * curve.virtual_quote_reserves // (vt + tokens)
    if q > curve.real_quote_reserves:
        q = curve.real_quote_reserves
    return q - (q * FEE_BPS + BPS - 1) // BPS


coins = {}
held = {}
done_trips = set()
first_time = None
now_time = 0
realized_sol = 0.0


def coin_of(mint):
    c = coins.get(mint)
    if c is None:
        c = Coin()
        coins[mint] = c
    return c


def on_batch(state, batch):
    global first_time, now_time, realized_sol
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        bt = e.get("block_time")
        if bt is not None:
            if first_time is None:
                first_time = bt
            if bt > now_time:
                now_time = bt
        if e["event"] == "CreateEvent":
            c = coin_of(e["mint"])
            c.creator = e.get("creator")
            c.created = e["slot"]
        elif e["event"] == "TradeEvent":
            c = coin_of(e["mint"])
            if c.creator is None:
                c.creator = e.get("creator")
            sol = int(e["sol_amount"]) / SOL
            c.last_real_sol = int(e["real_quote_reserves"]) / SOL
            if e["is_buy"]:
                if e["user"] == c.creator and c.created is not None \
                        and e["slot"] <= c.created + 1:
                    c.dev_buy_sol += sol
                elif e["user"] != c.creator:
                    c.others.add(e["user"])
            else:
                c.any_sell = True
                if e["user"] == c.creator:
                    c.dev_sold = True
            if e["mint"] not in touched:
                touched.append(e["mint"])

    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for f in batch["fills"]:
        h = held.get(f["mint"])
        if h is None:
            continue
        if f["side"] == "buy" and f["status"] == "filled":
            h.buy_filled = True
            h.buy_sol += int(f["quote_lamports"]) / SOL
            realized_sol -= int(f["quote_lamports"]) / SOL
        if f["side"] == "sell":
            h.exiting = False
            if f["status"] == "filled":
                realized_sol += int(f["quote_lamports"]) / SOL
            if f["mint"] not in state.positions:
                if h.buy_filled and h.buy_sol >= 0.01:
                    done_trips.add(f["mint"])
                held.pop(f["mint"], None)
        if f["side"] == "buy" and f["status"] != "filled" \
                and f["mint"] not in state.positions \
                and f["mint"] not in pending_mints and not h.buy_filled:
            held.pop(f["mint"], None)
    # Positions the harness closed itself (completion) end a trip too.
    for mint in list(held):
        h = held[mint]
        if h.buy_filled and mint not in state.positions \
                and mint not in pending_mints:
            if h.buy_sol >= 0.01:
                done_trips.add(mint)
            held.pop(mint, None)

    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx_sol = state.tx_fee_lamports() / SOL

    # 1. Exits first: probes leave as soon as they land; launch
    #    positions follow stop, creator-sell, ladder, trail, time.
    exposure_sol = 0.0
    sleeve_open = 0
    for mint in sorted(state.positions):
        pos = state.positions[mint]
        h = held.get(mint)
        if h is None:
            h = Held("probe", slot)
            h.buy_filled = True
            h.buy_sol = 0.01
            held[mint] = h
        cost = pos.cost_lamports / SOL
        exposure_sol += cost
        if h.kind != "probe":
            sleeve_open += 1
        if len(orders) >= cap or h.exiting or mint in pending_mints:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        value = liq_value(state, mint, pos.token_amount) / SOL - tx_sol
        if value > h.peak:
            h.peak = value
        gain = value / cost - 1 if cost > 0 else 0.0
        c = coins.get(mint)
        sell_part = 0.0
        if h.kind == "probe":
            sell_part = 1.0
        elif gain <= -STOP_LOSS:
            sell_part = 1.0
        elif c is not None and c.dev_sold:
            sell_part = 1.0
        elif gain >= TP2:
            sell_part = 1.0
        elif not h.took_tp1 and gain >= TP1:
            sell_part = TP1_PART
        elif h.peak >= cost * (1 + TRAIL_ARM) and value <= h.peak * (1 - TRAIL):
            sell_part = 1.0
        elif slot - h.opened >= MAX_HOLD:
            sell_part = 1.0
        if sell_part > 0:
            tokens = pos.token_amount if sell_part >= 1 \
                else pos.token_amount * int(round(sell_part * 1000)) // 1000
            if tokens > 0:
                orders.append({"side": "sell", "mint": mint,
                               "token_amount": tokens,
                               "max_slippage_bps": 10_000})
                h.exiting = True
                if sell_part < 1:
                    h.took_tp1 = True

    def try_buy(mint, stake_sol, slip_bps, kind):
        if len(orders) >= cap:
            return False
        amount = min(int(stake_sol * SOL),
                     state.max_buy_lamports(mint) * 97 // 100)
        if amount < MIN_TRIP_LAMPORTS:
            return False
        if amount + state.tx_fee_lamports() > state.free_cash_lamports():
            return False
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": slip_bps})
        held[mint] = Held(kind, slot)
        coin_of(mint).traded = True
        return True

    # 2. Launch entries, only inside the loss budget and exposure cap.
    open_count = state.committed_position_count()
    budget_ok = realized_sol > -LOSS_BUDGET_SOL \
        and exposure_sol < MAX_EXPOSURE_SOL
    if budget_ok and sleeve_open < MAX_SLEEVE_OPEN \
            and open_count < state.hello["caps"]["max_open_positions"]:
        for mint in touched:
            if sleeve_open >= MAX_SLEEVE_OPEN or len(orders) >= cap:
                break
            c = coins[mint]
            if c.traded or mint in held or mint in pending_mints \
                    or c.created is None:
                continue
            if slot - c.created > LAUNCH_MAX_AGE:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            rq = curve.real_quote_reserves / SOL
            if rq >= LAUNCH_MIN_REAL_SOL \
                    and c.dev_buy_sol >= LAUNCH_MIN_DEV_SOL \
                    and len(c.others) <= LAUNCH_MAX_OTHERS \
                    and not c.dev_sold and not c.any_sell:
                if try_buy(mint, LAUNCH_STAKE_SOL, LAUNCH_SLIP_BPS, "launch"):
                    sleeve_open += 1

    # 3. Guardrail pacing: distinct trips versus elapsed share of the
    #    6h window. Probe the deepest untouched curve when behind
    #    pace; late in the window accept shallower curves rather than
    #    miss the 20-trip floor.
    elapsed = 0 if first_time is None else max(0, now_time - first_time)
    have = len(done_trips | set(held))
    due = min(TARGET_TRIPS,
              -(-TARGET_TRIPS * (elapsed + 1800) // WINDOW_SECS))
    buys_queued = sum(1 for o in orders if o["side"] == "buy")
    if have < due and elapsed > 300 \
            and open_count + buys_queued \
            < state.hello["caps"]["max_open_positions"]:
        min_real = PROBE_LATE_MIN_REAL_SOL \
            if elapsed > WINDOW_SECS - 3600 else PROBE_MIN_REAL_SOL
        candidates = []
        for m in touched:
            c = coins[m]
            curve = state.curves.get(m)
            if not c.traded and m not in held and m not in pending_mints \
                    and curve is not None and not curve.complete \
                    and curve.real_quote_reserves / SOL >= min_real:
                candidates.append(m)
        candidates.sort(key=lambda m: -coins[m].last_real_sol)
        if candidates:
            try_buy(candidates[0], PROBE_SOL, 500, "probe")

    return orders[:cap]


if __name__ == "__main__":
    makefun_bot.run(on_batch)

"""Sprint Surfer: a deterministic paper-trading bot for the pump.fun 6h replay.

Protocol: agent-fun/replay/v2. The harness sends one JSON line per message on stdin
(hello, then one batch per slot-group, then done) and this bot answers exactly one
reply line per batch on stdout. The vendored shim in vendor/ owns that wire; this
file is only the strategy, driven through the shim's on_batch callback.

Idea, in one paragraph: a pump.fun coin's whole story is usually written in its
first seconds — the winners spike several-fold almost immediately and then bleed,
so buying after the move means buying the top. This bot therefore buys at the
launch itself, within a few slots of the CreateEvent, and only launches that pass
a rug filter: the creator put a little of their own SOL in but not a dump-sized
pile, a handful of other wallets piled in with them, the creator has not sold, and
the curve already holds some real SOL. It stakes a small fixed amount, banks half
the position fast when it pops, lets the rest ride behind a trailing stop, and cuts
everything else within seconds on a stop loss, a creator sale, a fade in flow, or
a short time limit. A pacing guard keeps the run above the guardrails (round trips
of at least 0.01 SOL on at least 20 coins) with tiny probe round trips when the
launch entries alone fall behind the pace.

Determinism: no clock, no randomness, no environment reads. All iteration is over
insertion-ordered dicts fed by the batch stream, and every amount is derived from
the state the shim hands over, so two runs on the same data answer byte for byte
alike. Diagnostics go to stderr only; stdout carries replies alone.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL

# --- tunables (all in SOL unless noted) -------------------------------------
MAX_AGE = 3              # slots after CreateEvent during which a first buy is allowed
MIN_RQ_SOL = 0.3         # real SOL reserves at entry, lower bound
MAX_RQ_SOL = 30.0        # real SOL reserves at entry, upper bound
MIN_DEV_BUY_SOL = 0.10   # creator's own buys in the create slot, lower bound
MAX_DEV_BUY_SOL = 1.0    # creator's own buys in the create slot, upper bound
MIN_BUYERS = 2           # distinct non-creator buyers seen before entry
MAX_BUYERS = 4           # more distinct buyers this early smells like a bundle
MAX_RUNUP = 1.2          # price now over the create price, at most
MIN_TRADES = 3           # trades seen before entry
STAKE_SOL = 0.05         # SOL put into one coin on the first buy
ADD_SOL = 0.05           # each pyramid add into a working position
MAX_POSITION_SOL = 0.20  # most SOL put into one position in total
MIN_BUY_SOL = 0.01       # smallest buy worth sending (also the round-trip floor)
BUY_SLIP_BPS = 10000     # buys go out wide open: a launch moves fast in the latency
STOP_LOSS = 0.15         # sell everything when value falls this far below cost
PARTIAL_TP = 1.00        # sell half the position once value is up this far
FULL_TP = 5.00           # sell everything once value is up this far
TRAIL_ARM = 1.00         # trailing stop arms once value reaches cost * (1 + arm)
TRAIL = 0.40             # sell when value falls this far below its peak
FADE_WINDOW = 10         # slots of tape the fade exit looks back over
FADE_NET_SOL = -0.5      # exit when net SOL over the fade window is below this
MAX_HOLD = 600           # slots before the time-limit exit
MAX_MAIN = 4             # most launch positions open at once (1 slot kept for probes)
MAX_EXPOSURE_SOL = 3.0   # most SOL at cost across all positions at once
CURVE_FEE = 0.0125       # protocol 95 bps + creator 30 bps, charged on each fill

# Guardrail pacing: the run must end with round trips on at least 20 coins.
TARGET_COINS = 25
TARGET_FILLS = 240
PROBE_SOL = 0.02         # probe buy size (above the 0.01 SOL round-trip floor)
MAX_PROBES = 1           # most probe round trips open at once

KEEP_SLACK = 8           # tape is kept this many slots past the longest lookback


class Launch:
    """What the bot has seen of one curve since its CreateEvent."""

    __slots__ = ("creator", "created", "vq0", "vt0", "dev_buy", "dev_sold",
                 "buyers", "trades", "recent", "done", "last_trade")

    def __init__(self, creator, created, vq0, vt0):
        self.creator = creator
        self.created = created
        self.vq0 = vq0              # create-time virtual quote reserves
        self.vt0 = vt0              # create-time virtual token reserves
        self.dev_buy = 0            # lamports the creator bought in the create slot
        self.dev_sold = False       # the creator has sold any amount
        self.buyers = set()         # distinct non-creator buyers
        self.trades = 0
        self.recent = []            # (slot, is_buy, sol_lamports) for the fade window
        self.done = False           # never buy this coin again
        self.last_trade = created


class Position:
    """A held launch position and what the bot remembers about it."""

    __slots__ = ("opened", "peak", "invested", "exiting", "filled",
                 "took_partial", "last_buy_price")

    def __init__(self, opened, price):
        self.opened = opened
        self.peak = 0.0          # best close value seen, in SOL
        self.invested = 0.0      # SOL sent in buys so far (fees included)
        self.exiting = False
        self.filled = False      # some buy of this position has filled
        self.took_partial = False
        self.last_buy_price = price


class Bot:
    def __init__(self):
        self.launches = {}       # mint -> Launch, insertion ordered
        self.positions = {}      # mint -> Position, insertion ordered
        self.probes = {}         # mint -> True once its probe buy has landed
        self.my_fills = 0        # own filled orders (harness closes excluded)
        self.my_coins = set()    # mints own fills landed on
        self.round_tripped = set()  # mints with a completed round trip
        self.first_time = None
        self.last_time = None

    # -- helpers -----------------------------------------------------------
    def launch_of(self, mint):
        launch = self.launches.get(mint)
        return launch

    def net_flow(self, launch, now, window):
        """Net recorded SOL (buys minus sells) over the last `window` slots."""
        net = 0
        for slot, is_buy, sol in reversed(launch.recent):
            if slot <= now - window:
                break
            net += sol if is_buy else -sol
        return net / LAMPORTS

    def trim(self, launch, now):
        horizon = now - FADE_WINDOW - KEEP_SLACK
        cut = 0
        recent = launch.recent
        while cut < len(recent) and recent[cut][0] <= horizon:
            cut += 1
        if cut:
            del recent[:cut]

    def _entry_ok(self, launch, now, rq_sol, price):
        """Rug filter on a launch seen within a few slots of its creation."""
        if launch.done or launch.created is None:
            return False
        if now - launch.created > MAX_AGE:
            launch.done = True
            return False
        if rq_sol < MIN_RQ_SOL or rq_sol > MAX_RQ_SOL:
            return False
        if launch.dev_sold:
            launch.done = True
            return False
        dev_buy_sol = launch.dev_buy / LAMPORTS
        if dev_buy_sol < MIN_DEV_BUY_SOL or dev_buy_sol > MAX_DEV_BUY_SOL:
            return False
        if launch.trades < MIN_TRADES:
            return False
        if len(launch.buyers) < MIN_BUYERS or len(launch.buyers) > MAX_BUYERS:
            return False
        if launch.vt0 <= 0 or launch.vq0 <= 0:
            return False
        create_price = launch.vq0 / launch.vt0
        if create_price <= 0 or price / create_price > MAX_RUNUP:
            return False
        return True

    # -- main callback -----------------------------------------------------
    def on_batch(self, state, batch):
        now = batch["slot"]
        evaluate = []
        for fill in batch["fills"]:
            if fill["status"] == "filled" and not fill["client_id"].startswith("_"):
                self.my_fills += 1
                self.my_coins.add(fill["mint"])
        for event in batch["events"]:
            if event.get("block_time") is not None:
                if self.first_time is None:
                    self.first_time = event["block_time"]
                if self.last_time is None or event["block_time"] > self.last_time:
                    self.last_time = event["block_time"]
            kind = event["event"]
            mint = event["mint"]
            if kind == "CreateEvent":
                launch = Launch(event.get("creator"),
                                event["slot"],
                                int(event["virtual_quote_reserves"]),
                                int(event["virtual_token_reserves"]))
                self.launches[mint] = launch
                evaluate.append(mint)
            elif kind == "TradeEvent":
                launch = self.launches.get(mint)
                if launch is None:
                    continue
                sol = int(event["sol_amount"])
                is_dev = event["user"] == launch.creator
                if event["is_buy"]:
                    if is_dev and event["slot"] == launch.created:
                        launch.dev_buy += sol
                    elif not is_dev:
                        launch.buyers.add(event["user"])
                else:
                    if is_dev:
                        launch.dev_sold = True
                launch.trades += 1
                launch.last_trade = event["slot"]
                launch.recent.append((event["slot"], event["is_buy"], sol))
                evaluate.append(mint)
            else:  # CompleteEvent
                launch = self.launches.get(mint)
                if launch is not None:
                    launch.done = True
        for mint in evaluate:
            launch = self.launches.get(mint)
            if launch is not None:
                self.trim(launch, now)

        marks = {m["mint"]: m for m in batch["marks"]}
        pending_by_mint = {}
        for pending in state.pending.values():
            pending_by_mint[pending.order["mint"]] = pending_by_mint.get(
                pending.order["mint"], 0) + 1

        orders = []
        cap = state.hello["caps"]["max_orders_per_batch"]
        tx_sol = state.tx_fee_lamports() / LAMPORTS

        # 1. Exits first: partial take-profit, full take-profit, stop loss,
        #    trailing stop, creator sale, fade, time limit.
        for mint, pos in list(self.positions.items()):
            held = state.positions.get(mint)
            curve = state.curves.get(mint)
            if held is None:
                if mint not in pending_by_mint:
                    del self.positions[mint]
                    launch = self.launches.get(mint)
                    if launch is not None and pos.filled:
                        launch.done = True
                continue
            pos.filled = True
            if curve is None or curve.complete:
                continue
            if mark := marks.get(mint):
                vq = int(mark["virtual_quote_reserves"])
                vt = int(mark["virtual_token_reserves"])
                rq_sol = int(mark["real_quote_reserves"]) / LAMPORTS
            else:
                vq = int(curve.virtual_quote_reserves)
                vt = int(curve.virtual_token_reserves)
                rq_sol = int(curve.real_quote_reserves) / LAMPORTS
            tokens = int(held.token_amount)
            value = (tokens * vq / (vt + tokens) / LAMPORTS) * (1 - CURVE_FEE) - tx_sol
            cost = int(held.cost_lamports) / LAMPORTS
            if value > pos.peak:
                pos.peak = value
            launch = self.launches.get(mint)
            # Bank half the position the first time it pops.
            if (not pos.took_partial and not pos.exiting and cost > 0
                    and value >= cost * (1 + PARTIAL_TP)
                    and tokens >= 2):
                if len(orders) < cap and mint not in pending_by_mint:
                    orders.append({"side": "sell", "mint": mint,
                                   "token_amount": tokens // 2,
                                   "max_slippage_bps": 10000})
                    pos.took_partial = True
                    pos.peak = 0.0  # re-arm the trailing stop on the remainder
                    self.round_tripped.add(mint)
                    continue
            should_exit = pos.exiting
            if not should_exit and cost > 0 and value >= cost * (1 + FULL_TP):
                should_exit = True
            if not should_exit and cost > 0 and value < cost * (1 - STOP_LOSS):
                should_exit = True
            if (not should_exit and pos.peak >= cost * (1 + TRAIL_ARM)
                    and value < pos.peak * (1 - TRAIL)):
                should_exit = True
            if not should_exit and launch is not None and launch.dev_sold:
                should_exit = True
            if (not should_exit and launch is not None and rq_sol < 1000
                    and self.net_flow(launch, now, FADE_WINDOW) < FADE_NET_SOL):
                should_exit = True
            if not should_exit and now - pos.opened > MAX_HOLD:
                should_exit = True
            if not should_exit:
                continue
            pos.exiting = True
            sell_pending = any(p.order["mint"] == mint and p.order["side"] == "sell"
                               for p in state.pending.values())
            if sell_pending:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": held.token_amount,
                           "max_slippage_bps": 10000})
            self.round_tripped.add(mint)

        # 2. Probe round trips: sell the whole probe as soon as its buy lands.
        for mint in list(self.probes):
            held = state.positions.get(mint)
            curve = state.curves.get(mint)
            if held is None:
                if mint not in pending_by_mint:
                    del self.probes[mint]
                continue
            if curve is None or curve.complete or mint in pending_by_mint:
                continue
            if len(orders) >= cap:
                break
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": held.token_amount,
                           "max_slippage_bps": 10000})
            self.probes[mint] = True
            self.round_tripped.add(mint)

        # Budgets shared by the adds and the entries below.
        free = state.free_cash_lamports() / LAMPORTS
        slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
        main_left = MAX_MAIN - len(self.positions)
        exposure = 0.0
        for mint, pos in self.positions.items():
            held = state.positions.get(mint)
            exposure += max(pos.invested,
                            int(held.cost_lamports) / LAMPORTS if held else 0.0)

        # 3a. Pyramid adds: a position that is already up and still seeing
        #     net buy flow gets more size, up to MAX_POSITION_SOL.
        for mint, pos in list(self.positions.items()):
            if len(orders) >= cap:
                break
            if pos.exiting or not pos.filled:
                continue
            if pos.invested >= MAX_POSITION_SOL - MIN_BUY_SOL:
                continue
            held = state.positions.get(mint)
            curve = state.curves.get(mint)
            launch = self.launches.get(mint)
            if held is None or curve is None or curve.complete or launch is None:
                continue
            if mint in pending_by_mint or mint in self.probes:
                continue
            if now - launch.created > 120:
                continue
            if mark := marks.get(mint):
                vq = int(mark["virtual_quote_reserves"])
                vt = int(mark["virtual_token_reserves"])
            else:
                vq = int(curve.virtual_quote_reserves)
                vt = int(curve.virtual_token_reserves)
            tokens = int(held.token_amount)
            value = (tokens * vq / (vt + tokens) / LAMPORTS) * (1 - CURVE_FEE) - tx_sol
            cost = int(held.cost_lamports) / LAMPORTS
            if cost <= 0 or value < cost * 1.20:
                continue
            if self.net_flow(launch, now, 30) <= 0:
                continue
            price = vq / max(1, vt)
            if price < pos.last_buy_price:
                continue
            cap_sol = state.max_buy_lamports(mint) / LAMPORTS
            amount = min(cap_sol, ADD_SOL, MAX_POSITION_SOL - pos.invested,
                         MAX_EXPOSURE_SOL - exposure)
            if amount > free - tx_sol:
                amount = free - tx_sol
            if amount < MIN_BUY_SOL:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": int(amount * LAMPORTS),
                           "max_slippage_bps": BUY_SLIP_BPS})
            free -= amount + tx_sol
            exposure += amount
            pos.invested += amount
            pos.last_buy_price = price

        # 3b. Launch entries, in the order the batch's events arrived.
        for mint in evaluate:
            if len(orders) >= cap:
                break
            if mint in self.positions or mint in self.probes:
                continue
            if mint in pending_by_mint:
                continue
            launch = self.launches.get(mint)
            if launch is None or launch.done:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if slots_left <= 0 or main_left <= 0:
                continue
            price = (int(curve.virtual_quote_reserves)
                     / max(1, int(curve.virtual_token_reserves)))
            rq_sol = int(curve.real_quote_reserves) / LAMPORTS
            if not self._entry_ok(launch, now, rq_sol, price):
                continue
            cap_sol = state.max_buy_lamports(mint) / LAMPORTS
            amount = min(cap_sol, STAKE_SOL, MAX_EXPOSURE_SOL - exposure)
            if amount > free - tx_sol:
                amount = free - tx_sol
            if amount < MIN_BUY_SOL:
                continue
            lamports = int(amount * LAMPORTS)
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": lamports,
                           "max_slippage_bps": BUY_SLIP_BPS})
            free -= amount + tx_sol
            exposure += amount
            self.positions[mint] = Position(now, price)
            self.positions[mint].invested = amount
            launch.done = True
            slots_left -= 1
            main_left -= 1

        # 4. Guardrail pacing: open a probe when fills or coins lag the pace.
        if (len(self.probes) < MAX_PROBES and slots_left > 0
                and self.first_time is not None and self.last_time is not None):
            elapsed = self.last_time - self.first_time
            pace = min(1.0, elapsed / (6 * 3600))
            need_coins = len(self.round_tripped) < int(TARGET_COINS * pace) + 1
            need_fills = self.my_fills < int(TARGET_FILLS * pace)
            if need_coins or need_fills:
                min_rq = PROBE_SOL * 10000 / state.hello["caps"]["max_order_bps_of_real_reserve"]
                for mint in evaluate:
                    if len(orders) >= cap or len(self.probes) >= MAX_PROBES:
                        break
                    if (mint in self.positions or mint in self.probes
                            or mint in pending_by_mint
                            or mint in state.positions):
                        continue
                    if need_coins and not need_fills and mint in self.my_coins:
                        continue
                    curve = state.curves.get(mint)
                    if curve is None or curve.complete:
                        continue
                    if int(curve.real_quote_reserves) / LAMPORTS < min_rq * 1.5:
                        continue
                    if free < PROBE_SOL + 2 * tx_sol:
                        break
                    orders.append({"side": "buy", "mint": mint,
                                   "quote_lamports": int(PROBE_SOL * LAMPORTS),
                                   "max_slippage_bps": BUY_SLIP_BPS})
                    self.probes[mint] = False
                    free -= PROBE_SOL + tx_sol
        return orders


if __name__ == "__main__":
    makefun_bot.run(Bot().on_batch)

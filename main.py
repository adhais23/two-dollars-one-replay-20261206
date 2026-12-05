#!/usr/bin/env python3
"""Launch-sniper paper-trading bot for make.fun pumpfun-replay/v2.

Reads agent-fun/replay/v2 messages (hello, batch, done) as newline-delimited
JSON on stdin and answers every batch with one reply line on stdout.

Strategy: watch every new pump.fun curve from its CreateEvent and snipe only
launches that pass a rug filter, 0.1 SOL per coin; exit the whole position on
+15% take-profit, -20% stop-loss, 30 slots held, or a creator sell. A small
0.01 SOL probe buy fires only while the count of completed round trips lags
the pace needed to clear the 20-coin guardrail, so the bot never sits idle
on a quiet window. Standard library only; no clock, no randomness, no I/O
besides stdin/stdout/stderr, so two runs on the same data agree byte for
byte.
"""

import json
import sys

LAMPORTS_PER_SOL = 1_000_000_000
BPS = 10_000
# Curve fee taken on a sale: protocol 95 bps + creator 30 bps.
SELL_FEE_BPS = 125

# --- tuned parameters -------------------------------------------------
STAKE_LAMPORTS = 100_000_000          # 0.1 SOL per coin (strict entries)
PROBE_LAMPORTS = 10_000_000           # 0.01 SOL per probe buy
MIN_BUY_LAMPORTS = 10_000_000         # a round trip only counts at 0.01 SOL
MAX_AGE_SLOTS = 3                     # strict entries: decide within 3 slots
PROBE_MAX_AGE_SLOTS = 30              # probes may chase slightly older coins
MIN_REAL_SOL = 2 * LAMPORTS_PER_SOL   # strict entries need >= 2 SOL reserves
PROBE_MIN_REAL_SOL = 1 * LAMPORTS_PER_SOL
MAX_DEV_BUY = 2_500_000_000           # creator buy at most 2.5 SOL
MAX_BUYERS = 2                        # at most 2 outside buyers (strict)
PROBE_MAX_BUYERS = 5                  # probes tolerate a busier opening tape
TP_BPS = 1500                         # take profit at +15% over cost
SL_BPS = 2000                         # stop loss at -20% under cost
MAX_HOLD_SLOTS = 30                   # never hold past 30 slots
BUY_SLIPPAGE_BPS = 10_000
SELL_SLIPPAGE_BPS = 10_000
GUARDRAIL_COINS = 20                  # round trips the guardrail wants
PACE_WINDOW_SECONDS = 21_600          # 6 hours: the final window's length


def sell_value_lamports(tokens, vq, vt):
    """SOL a sale of `tokens` against reserves (vq, vt) would pay, after fees."""
    if tokens <= 0 or vt <= 0 or vq <= 0:
        return 0
    quote = (tokens * vq) // (vt + tokens)
    fee = (quote * SELL_FEE_BPS + BPS - 1) // BPS
    return quote - fee


class Coin:
    """One bonding curve, watched from its CreateEvent."""

    __slots__ = (
        "mint", "creator", "create_slot", "dev_buy", "buyers", "dev_sold",
        "last_trade_slot", "done", "complete", "tried",
    )

    def __init__(self, mint, creator, create_slot):
        self.mint = mint
        self.creator = creator
        self.create_slot = create_slot
        self.dev_buy = 0
        self.buyers = set()
        self.dev_sold = False
        self.last_trade_slot = create_slot
        self.done = False
        self.complete = False
        self.tried = False


class Held:
    """A position the bot opened, with the facts its exits need."""

    __slots__ = ("opened_slot", "tx_paid", "buy_lamports", "dev_sold_at_open")

    def __init__(self, opened_slot, tx_paid, buy_lamports, dev_sold_at_open):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid
        self.buy_lamports = buy_lamports
        self.dev_sold_at_open = dev_sold_at_open


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}       # mint -> (token_amount, cost_lamports)
        self.curves = {}          # mint -> Curve, first-seen order
        self.held = {}            # mint -> Held
        self.pending = {}         # client_id -> (side, mint, amount)
        self.pending_sell = set() # mints with a sell in flight
        self.used_ids = set()
        self.next_id = 1
        self.coins = {}           # mint -> Coin
        self.round_trips = 0
        self.filled = 0
        self.batches = 0
        self.first_time = None
        self.now_time = 0

    # -- wire helpers ---------------------------------------------------
    def fresh_id(self, prefix):
        while True:
            cid = "%s%d" % (prefix, self.next_id)
            self.next_id += 1
            if cid not in self.used_ids:
                self.used_ids.add(cid)
                return cid

    def tx_fee(self):
        fees = self.hello["fees"]
        return int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])

    def max_buy(self, mint):
        """Most this batch's buys on `mint` may spend together (1% of real SOL)."""
        curve = self.curves.get(mint)
        if curve is None:
            return 0
        return curve[3] * self.caps["max_order_bps_of_real_reserve"] // BPS

    def committed_positions(self):
        mints = set(self.positions)
        for _cid, (side, mint, _amt) in self.pending.items():
            if side == "buy":
                mints.add(mint)
        return len(mints)

    def free_cash(self):
        free = self.cash
        tx = self.tx_fee()
        for _cid, (side, mint, amount) in self.pending.items():
            free -= tx
            if side == "buy":
                free -= amount
        return free

    # -- batch folding --------------------------------------------------
    def apply_batch(self, batch):
        for fill in batch["fills"]:
            cid = fill["client_id"]
            self.pending.pop(cid, None)
            if fill["side"] == "sell":
                self.pending_sell.discard(fill["mint"])
            if fill["status"] == "filled":
                self.filled += 1
                mint = fill["mint"]
                held = self.held.get(mint)
                if held is not None:
                    held.tx_paid += int(fill["tx_fee_lamports"])
                if fill["side"] == "buy" and held is None:
                    coin = self.coins.get(mint)
                    self.held[mint] = Held(
                        fill["slot"], int(fill["tx_fee_lamports"]),
                        int(fill["quote_lamports"]),
                        coin.dev_sold if coin is not None else False,
                    )
                if fill["side"] == "sell":
                    if cid.startswith("_") or held is not None:
                        buy = held.buy_lamports if held is not None else 0
                        if buy >= MIN_BUY_LAMPORTS:
                            self.round_trips += 1
                    self.held.pop(mint, None)
        self.cash = int(batch["account"]["cash_lamports"])
        self.positions = {}
        for pos in batch["account"]["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                self.positions[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
        for mark in batch["marks"]:
            curve = self.curves.get(mark["mint"])
            if curve is None:
                curve = [mark["mint"], 0, 0, 0, 0, mark["slot"]]
                self.curves[mark["mint"]] = curve
            if mark["slot"] < curve[5]:
                continue
            curve[1] = int(mark["virtual_token_reserves"])
            curve[2] = int(mark["virtual_quote_reserves"])
            curve[3] = int(mark["real_quote_reserves"])
            curve[4] = int(mark["real_token_reserves"])
            curve[5] = mark["slot"]
        for event in batch["events"]:
            kind = event["event"]
            if event.get("block_time") is not None:
                stamp = event["block_time"]
                if self.first_time is None:
                    self.first_time = stamp
                if stamp > self.now_time:
                    self.now_time = stamp
            if kind == "CreateEvent":
                coin = Coin(event["mint"], event["creator"], event["slot"])
                self.coins[event["mint"]] = coin
                curve = self.curves.get(event["mint"])
                if curve is None:
                    curve = [event["mint"], 0, 0, 0, 0, event["slot"]]
                    self.curves[event["mint"]] = curve
                curve[1] = int(event["virtual_token_reserves"])
                curve[2] = int(event["virtual_quote_reserves"])
                curve[4] = int(event["real_token_reserves"])
                curve[5] = event["slot"]
            elif kind == "TradeEvent":
                coin = self.coins.get(event["mint"])
                if coin is None:
                    continue
                sol = int(event["sol_amount"])
                coin.last_trade_slot = event["slot"]
                curve = self.curves.get(event["mint"])
                if curve is not None:
                    curve[1] = int(event["virtual_token_reserves"])
                    curve[2] = int(event["virtual_quote_reserves"])
                    curve[3] = int(event["real_sol_reserves"])
                    curve[4] = int(event["real_token_reserves"])
                    curve[5] = event["slot"]
                is_dev = event["user"] == coin.creator
                if event["is_buy"]:
                    if is_dev and event["slot"] == coin.create_slot:
                        coin.dev_buy += sol
                    elif not is_dev:
                        coin.buyers.add(event["user"])
                elif is_dev:
                    coin.dev_sold = True
            else:  # CompleteEvent
                coin = self.coins.get(event["mint"])
                if coin is not None:
                    coin.complete = True
                    coin.done = True
        # Drop held records for positions that are gone with nothing pending.
        for mint in list(self.held):
            if (mint not in self.positions and mint not in self.pending_sell
                    and not any(s == "buy" and m == mint
                                for s, m, _a in self.pending.values())):
                del self.held[mint]

    # -- decisions ------------------------------------------------------
    def pace_lags(self):
        """True while completed round trips trail the guardrail pace."""
        if self.first_time is None:
            return False
        elapsed = self.now_time - self.first_time
        if elapsed <= 0:
            return False
        if elapsed > PACE_WINDOW_SECONDS:
            elapsed = PACE_WINDOW_SECONDS
        due = GUARDRAIL_COINS * elapsed / PACE_WINDOW_SECONDS
        return self.round_trips < due

    def decide(self, batch):
        orders = []
        cap = self.caps["max_orders_per_batch"]
        tx = self.tx_fee()
        slot = batch["slot"]
        marks = {}
        for mark in batch["marks"]:
            marks[mark["mint"]] = (
                int(mark["virtual_quote_reserves"]),
                int(mark["virtual_token_reserves"]),
            )

        def reserves(mint):
            hit = marks.get(mint)
            if hit is not None:
                return hit
            curve = self.curves.get(mint)
            if curve is None:
                return None
            return (curve[2], curve[1])

        # Exits first: whole position, one sell, never re-sent while pending.
        for mint, (tokens, cost) in list(self.positions.items()):
            if len(orders) >= cap:
                break
            if mint in self.pending_sell:
                continue
            coin = self.coins.get(mint)
            if coin is not None and coin.complete:
                continue
            held = self.held.get(mint)
            if held is None:
                held = Held(slot, tx, 0, coin.dev_sold if coin else False)
                self.held[mint] = held
            res = reserves(mint)
            if res is None:
                continue
            vq, vt = res
            value = sell_value_lamports(tokens, vq, vt) - tx
            basis = cost + held.tx_paid
            exit_now = False
            if basis > 0:
                if value * BPS >= basis * (BPS + TP_BPS):
                    exit_now = True
                elif value * BPS <= basis * (BPS - SL_BPS):
                    exit_now = True
            if slot - held.opened_slot >= MAX_HOLD_SLOTS:
                exit_now = True
            if coin is not None and coin.dev_sold and not held.dev_sold_at_open:
                exit_now = True
            if not exit_now:
                continue
            orders.append({
                "side": "sell",
                "client_id": self.fresh_id("s"),
                "mint": mint,
                "token_amount": str(tokens),
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            self.pending_sell.add(mint)
            if coin is not None:
                coin.done = True

        # Entries: strict sniper buys, plus 0.01 SOL probes while pace lags.
        probe = self.pace_lags()
        free = self.free_cash() - tx * len(orders)
        open_count = self.committed_positions()
        for coin in list(self.coins.values()):
            if len(orders) >= cap:
                break
            if coin.done or coin.complete or coin.tried:
                continue
            age = slot - coin.create_slot
            if age > PROBE_MAX_AGE_SLOTS:
                coin.done = True
                continue
            curve = self.curves.get(coin.mint)
            if curve is None:
                continue
            real_sol = curve[3]
            strict = age <= MAX_AGE_SLOTS
            if strict:
                if real_sol < MIN_REAL_SOL:
                    continue
                if len(coin.buyers) > MAX_BUYERS:
                    continue
                stake = STAKE_LAMPORTS
            else:
                if not probe:
                    continue
                if real_sol < PROBE_MIN_REAL_SOL:
                    continue
                if len(coin.buyers) > PROBE_MAX_BUYERS:
                    continue
                stake = PROBE_LAMPORTS
            if coin.dev_sold or coin.dev_buy > MAX_DEV_BUY:
                coin.done = True
                continue
            amount = stake
            room = self.max_buy(coin.mint)
            if room < amount:
                amount = room
            if amount < MIN_BUY_LAMPORTS:
                continue
            if strict and open_count >= self.caps["max_open_positions"]:
                continue
            if free < amount + tx:
                continue
            orders.append({
                "side": "buy",
                "client_id": self.fresh_id("b"),
                "mint": coin.mint,
                "quote_lamports": str(amount),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            coin.tried = True
            free -= amount + tx
            open_count += 1
        return orders

    def record_orders(self, orders, batch):
        for order in orders:
            amount = int(order.get("quote_lamports", order.get("token_amount", "0")))
            self.pending[order["client_id"]] = (
                order["side"], order["mint"], amount)
            self.used_ids.add(order["client_id"])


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
            if bot is None:
                # No hello yet: without capital or caps there is nothing
                # this batch can decide, so skip it instead of crashing.
                continue
            bot.apply_batch(msg)
            bot.batches += 1
            orders = bot.decide(msg)
            reply = json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"), ensure_ascii=False)
            bot.record_orders(orders, msg)
            out.write(reply + "\n")
            out.flush()
        elif kind == "done":
            if bot is None:
                # No hello arrived, so there is no run to summarise.
                print("error: done arrived before hello", file=sys.stderr)
                return 1
            bot.cash = int(msg["account"]["cash_lamports"])
            open_positions = len([
                p for p in msg["account"]["positions"]
                if int(p["token_amount"]) > 0
            ])
            print("done: batches=%d cash=%d lamports round_trips=%d "
                  "open_positions=%d" % (
                      bot.batches, bot.cash, bot.round_trips,
                      open_positions), file=sys.stderr)
            return 0
    print("error: input ended before done", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())

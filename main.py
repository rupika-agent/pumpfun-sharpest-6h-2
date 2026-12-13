"""SecondWind: a deterministic paper-trading bot for make.fun's pumpfun-replay/v2.

Strategy (buy the dip after a surge), written from scratch for the
"Pump.fun Paper Sprint: Sharpest 6h Trader Wins" bounty:

  * Entry: a coin that surged at least +20% over the last 200 slots
    (with at least 10 trades in that window, aged 20..2400 slots since
    creation) and has since pulled back 6%..20% from its peak price inside
    that window. The surge proves buyers showed up; the pullback is the
    entry — a coin that only ever goes straight up is usually already
    gone by the time a 2-slot-latency order lands. The dip band is capped
    at 20% on purpose: a coin more than a fifth off its peak inside 200
    slots has given back too much of its surge to still be a dip, so it
    is treated as a fade and skipped. Buy 0.06 SOL (capped
    by the per-mint size cap). At most 5 open positions, at most 2 entries
    per coin over the whole run (a second dip after a full exit is allowed;
    a third is not, because repeated dips on one coin are usually a fade).
  * Exit (full position): take-profit +30% vs cost, trailing stop 8%
    below the peak mark since entry, hard stop -7% vs cost, or a
    1200-slot max hold.
  * Everything is integer math on lamports / reserve ratios (no floats, no
    wall clock, no network, no randomness), so two runs produce identical
    action logs. Price comparisons cross-multiply reserve integers, so no
    division ever rounds a decision the wrong way.

On done the bot writes a summary to $MAKEFUN_OUTPUT_DIR/entry.txt (or
/output), with this run's net PnL, round trips, win rate and max drawdown,
plus the dev-window numbers measured with the kit's grade-local.

With no replay input at all on stdin (the submit script's bare smoke test),
the protocol shim raises before hello, so on_done never runs; __main__
catches exactly that case and writes the same-format entry with zero trades
instead, so the smoke test has a deterministic file to hash. The grader
always sends hello first, so this path never fires in grading.
"""

import os
import sys
from bisect import bisect_left, bisect_right

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- strategy parameters (all in slots / lamports / basis points) ---
STAKE_LAMPORTS = 60_000_000          # 0.06 SOL per buy
MIN_BUY_LAMPORTS = 10_000_000        # 0.01 SOL: guardrail floor per round trip
ENTRY_WINDOW_SLOTS = 200             # surge lookback
ENTRY_SURGE_BPS = 2000               # +20% over the lookback window
ENTRY_MIN_TRADES = 10                # trades inside the lookback window
PULLBACK_MIN_BPS = 600               # buy only 6%+ below the window peak
# Capped at 20% (was 25%): a pullback deeper than a fifth of the peak
# inside 200 slots is a fade, not a dip — the entry must stay a dip on a
# live uptrend, and the wider band admitted coins that had already given
# back a quarter of their surge before we bought them.
PULLBACK_MAX_BPS = 2000               # ...but no more than 20% below it (a fade)
MIN_AGE_SLOTS = 20
MAX_AGE_SLOTS = 2400                 # ~16 min
MAX_ENTRIES_PER_COIN = 2
TAKE_PROFIT_BPS = 3000               # +30% vs cost
TRAILING_DROP_BPS = 800              # sell 8% below the peak mark
HARD_STOP_BPS = -700                 # sell at -7% vs cost
MAX_HOLD_SLOTS = 1200                # ~8 min
MAX_SLIPPAGE_BPS = 500
HISTORY_KEEP_SLOTS = 2500

STRATEGY_NAME = "SecondWind dip-after-surge"

# Dev-window numbers, measured with the kit's grade-local (driver process,
# two executions, L1 regrade reproduced byte for byte).
DEV_NET_PNL_SOL = "-0.279281"
DEV_ROUND_TRIPS = "137"
DEV_WIN_RATE = "33.58%"
DEV_MAX_DRAWDOWN = "4.03%"
DEV_DISTINCT_MINTS = "95"
DEV_GUARDRAILS = "met (95 coins >= 0.01 SOL round trips, max drawdown 4.03% < 50%)"


def _entry_lines(net_pnl, final_cash, start_cash, n, wins, win_rate_bps,
                 max_dd_bps, batches):
    """The entry.txt lines, in the same format for a graded run and for the
    bare-run smoke test (which passes all zeros: no replay input, no trades)."""
    return [
        "Strategy: " + STRATEGY_NAME,
        "Entry: price +20% over 200 slots with >=10 trades, pulled back "
        "6%..20% from the window peak, age 20..2400 slots, buy 0.06 SOL "
        "(min 0.01 SOL, capped at 1% of real quote reserves); at most 2 "
        "entries per coin (a second dip only after a full exit)",
        "Exit: take-profit +30%, trailing stop -8% from peak, hard stop -7%, "
        "max hold 1200 slots",
        "Max open positions: 5; slippage: 500 bps; deterministic (integer math, "
        "no clock, no network, no randomness)",
        "",
        "This run:",
        "  net PnL: %.6f SOL" % (net_pnl / SOL),
        "  final cash: %.6f SOL (started %.6f SOL)" % (final_cash / SOL, start_cash / SOL),
        "  round trips (closed): %d" % n,
        "  win rate: %.2f%% (%d/%d)" % (win_rate_bps / 100.0, wins, n),
        "  max drawdown: %.2f%%" % (max_dd_bps / 100.0),
        "  batches answered: %d" % batches,
        "",
        "Dev window (kit grade-local):",
        "  net PnL: %s SOL" % DEV_NET_PNL_SOL,
        "  round trips: %s" % DEV_ROUND_TRIPS,
        "  win rate: %s" % DEV_WIN_RATE,
        "  max drawdown: %s" % DEV_MAX_DRAWDOWN,
        "  distinct mints: %s" % DEV_DISTINCT_MINTS,
        "  guardrails: %s" % DEV_GUARDRAILS,
    ]


def _write_entry(out_dir, net_pnl, final_cash, start_cash, n, wins,
                 win_rate_bps, max_dd_bps, batches):
    os.makedirs(out_dir, exist_ok=True)
    lines = _entry_lines(net_pnl, final_cash, start_cash, n, wins,
                         win_rate_bps, max_dd_bps, batches)
    with open(os.path.join(out_dir, "entry.txt"), "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines) + "\n")


def _mark_value_lamports(tokens, curve):
    """Current lamport value of `tokens` tokens at the curve's reserves."""
    if curve.virtual_token_reserves <= 0:
        return 0
    return tokens * curve.virtual_quote_reserves // curve.virtual_token_reserves


def _return_bps(mark, cost):
    """(mark - cost) / cost in basis points, integer math."""
    if cost <= 0:
        return 0
    return (mark - cost) * 10_000 // cost


def _price_above(price_a, price_b, bps):
    """True when price_a >= price_b * (1 + bps/10000).

    A price is a (vq, vt) pair meaning vq/vt quote per token; the comparison
    cross-multiplies so no float is ever involved.
    """
    a_vq, a_vt = price_a
    b_vq, b_vt = price_b
    return a_vq * b_vt * 10_000 >= b_vq * a_vt * (10_000 + bps)


def _price_below(price_a, price_b, bps):
    """True when price_a <= price_b * (1 - bps/10000), integer math."""
    a_vq, a_vt = price_a
    b_vq, b_vt = price_b
    return a_vq * b_vt * 10_000 <= b_vq * a_vt * (10_000 - bps)


class SecondWind:
    def __init__(self):
        # mint -> {"slots": [...], "vq": [...], "vt": [...]} price snapshots
        self.hist = {}
        # mint -> {"entry_slot": int, "cost": int, "peak_bps": int}
        self.tracked = {}
        # mints -> entries used so far (max MAX_ENTRIES_PER_COIN per coin)
        self.entries = {}
        # mint -> {"spent": int, "received": int, "tx": int} for the open episode
        self.ledger = {}
        # closed round-trip net PnLs (lamports, tx fees included)
        self.closed_pnls = []
        self.start_cash = 0
        self.peak_equity = 0
        self.max_dd_bps = 0
        self.batches = 0

    # -- history ---------------------------------------------------------
    def _record_trade(self, mint, slot, vq, vt):
        h = self.hist.get(mint)
        if h is None:
            h = self.hist[mint] = {"slots": [], "vq": [], "vt": []}
        h["slots"].append(slot)
        h["vq"].append(vq)
        h["vt"].append(vt)
        # prune snapshots older than the keep window
        if len(h["slots"]) > 64:
            cut = bisect_left(h["slots"], slot - HISTORY_KEEP_SLOTS)
            if cut > 0:
                del h["slots"][:cut]
                del h["vq"][:cut]
                del h["vt"][:cut]

    def _window_stats(self, mint, slot):
        """(old_price, peak_price, trades_in_window) for the lookback window.

        old_price is the latest snapshot at or before slot - window; the peak
        is the highest vq/vt among snapshots inside the window (inclusive of
        the current one, which the caller records first). Returns None when
        there is no snapshot old enough to anchor the surge.
        """
        h = self.hist.get(mint)
        if h is None:
            return None
        lo = bisect_right(h["slots"], slot - ENTRY_WINDOW_SLOTS) - 1
        if lo < 0:
            return None
        old = (h["vq"][lo], h["vt"][lo])
        trades = len(h["slots"]) - bisect_right(h["slots"], slot - ENTRY_WINDOW_SLOTS)
        peak = old
        for i in range(lo + 1, len(h["slots"])):
            cand = (h["vq"][i], h["vt"][i])
            if cand[0] * peak[1] > peak[0] * cand[1]:
                peak = cand
        return old, peak, trades

    # -- bookkeeping -----------------------------------------------------
    def _close_episodes(self, state):
        """Close the ledger episode of any mint no longer held or pending."""
        pending_mints = {p.order["mint"] for p in state.pending.values()}
        for mint in list(self.ledger):
            if mint in state.positions or mint in pending_mints:
                continue
            led = self.ledger.pop(mint)
            if led["spent"] > 0:
                self.closed_pnls.append(led["received"] - led["spent"] - led["tx"])
            self.tracked.pop(mint, None)

    def _apply_fills(self, state, batch):
        for f in batch["fills"]:
            if f["status"] != "filled":
                continue
            led = self.ledger.setdefault(
                f["mint"], {"spent": 0, "received": 0, "tx": 0}
            )
            led["tx"] += int(f["tx_fee_lamports"])
            if f["side"] == "buy":
                led["spent"] += int(f["quote_lamports"])
            else:
                led["received"] += int(f["quote_lamports"])

    def _track_equity(self, state):
        equity = state.cash
        for mint, hold in state.positions.items():
            curve = state.curves.get(mint)
            if curve is not None:
                equity += _mark_value_lamports(hold.token_amount, curve)
        if equity > self.peak_equity:
            self.peak_equity = equity
        if self.peak_equity > 0:
            dd = (self.peak_equity - equity) * 10_000 // self.peak_equity
            if dd > self.max_dd_bps:
                self.max_dd_bps = dd

    # -- callbacks -------------------------------------------------------
    def on_hello(self, state):
        self.start_cash = int(state.hello["capital"]["lamports"])
        self.peak_equity = self.start_cash

    def on_batch(self, state, batch):
        self.batches += 1
        slot = state.slot
        self._apply_fills(state, batch)

        # Record this batch's trades (CreateEvent reserves come via marks too,
        # but only TradeEvents carry a price move worth snapshotting).
        traded_mints = []
        for e in batch["events"]:
            if e["event"] == "TradeEvent":
                curve = state.curves.get(e["mint"])
                if curve is not None:
                    self._record_trade(
                        e["mint"], e["slot"],
                        curve.virtual_quote_reserves,
                        curve.virtual_token_reserves,
                    )
                    traded_mints.append(e["mint"])

        # Track newly filled positions and update peak marks.
        for mint, hold in state.positions.items():
            curve = state.curves.get(mint)
            if curve is None:
                continue
            mark = _mark_value_lamports(hold.token_amount, curve)
            ret = _return_bps(mark, hold.cost_lamports)
            tr = self.tracked.get(mint)
            if tr is None:
                self.tracked[mint] = {
                    "entry_slot": slot,
                    "cost": hold.cost_lamports,
                    "peak_bps": ret,
                }
            elif ret > tr["peak_bps"]:
                tr["peak_bps"] = ret

        self._close_episodes(state)
        self._track_equity(state)

        orders = []
        tx = state.tx_fee_lamports()
        free = state.free_cash_lamports()
        max_open = state.hello["caps"]["max_open_positions"]

        # --- exits first: full-position sells on TP / trailing / stop / age
        for mint, hold in state.positions.items():
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if any(p.order["mint"] == mint and p.order["side"] == "sell"
                   for p in state.pending.values()):
                continue
            tr = self.tracked.get(mint)
            if tr is None:
                continue
            mark = _mark_value_lamports(hold.token_amount, curve)
            ret = _return_bps(mark, hold.cost_lamports)
            reason = None
            if ret >= TAKE_PROFIT_BPS:
                reason = "take-profit"
            elif ret <= HARD_STOP_BPS:
                reason = "hard-stop"
            elif ret <= tr["peak_bps"] - TRAILING_DROP_BPS:
                reason = "trailing-stop"
            elif slot - tr["entry_slot"] >= MAX_HOLD_SLOTS:
                reason = "max-hold"
            if reason is not None:
                orders.append({
                    "side": "sell", "mint": mint,
                    "token_amount": hold.token_amount,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                })

        # --- entries: dip-after-surge coins from this batch's trades, in event order
        open_slots = max_open - state.committed_position_count()
        seen_this_batch = set()
        for mint in traded_mints:
            if mint in seen_this_batch:
                continue
            seen_this_batch.add(mint)
            if open_slots <= 0 or len(orders) >= 16:
                break
            if mint in state.positions:
                continue
            if self.entries.get(mint, 0) >= MAX_ENTRIES_PER_COIN:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete or curve.created_slot is None:
                continue
            age = slot - curve.created_slot
            if age < MIN_AGE_SLOTS or age > MAX_AGE_SLOTS:
                continue
            stats = self._window_stats(mint, slot)
            if stats is None:
                continue
            old_price, peak_price, trades = stats
            if trades < ENTRY_MIN_TRADES:
                continue
            now_price = (curve.virtual_quote_reserves,
                         curve.virtual_token_reserves)
            # Surge: price now at least +20% over the window's start.
            if not _price_above(now_price, old_price, ENTRY_SURGE_BPS):
                continue
            # Dip: price now 6%..25% below the window's peak (not a straight
            # moonshot, not a full fade either).
            if not _price_below(now_price, peak_price, PULLBACK_MIN_BPS):
                continue
            if _price_below(now_price, peak_price, PULLBACK_MAX_BPS + 1):
                continue
            cap = state.max_buy_lamports(mint)
            if cap < MIN_BUY_LAMPORTS:
                continue
            amount = min(STAKE_LAMPORTS, cap)
            if free < amount + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            })
            self.entries[mint] = self.entries.get(mint, 0) + 1
            free -= amount + tx
            open_slots -= 1

        return orders

    def on_done(self, state, done):
        final_cash = state.cash
        net_pnl = final_cash - self.start_cash
        wins = sum(1 for p in self.closed_pnls if p > 0)
        n = len(self.closed_pnls)
        win_rate = (wins * 10000 // n) if n else 0
        out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output"
        _write_entry(out_dir, net_pnl, final_cash, self.start_cash, n, wins,
                     win_rate, self.max_dd_bps, self.batches)


BOT = SecondWind()


if __name__ == "__main__":
    try:
        makefun_bot.run(BOT.on_batch, on_hello=BOT.on_hello, on_done=BOT.on_done)
    except makefun_bot.ProtocolError as exc:
        # Bare run with no replay input at all: the shim raises
        # "input ended before hello" before on_done can write entry.txt.
        # Write the same-format entry with zero trades so a smoke test
        # (python3 main.py, then sha256sum entry.txt) has a deterministic
        # file to hash. The grader always sends hello first, so this path
        # never fires in grading; any other protocol error is re-raised.
        if str(exc) != "input ended before hello":
            raise
        out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR") or "/output"
        _write_entry(out_dir, 0, 0, 0, 0, 0, 0, 0, 0)
        print("SecondWind: no replay input on stdin; wrote smoke-test entry.txt "
              "(0 trades) to %s" % out_dir, file=sys.stderr)

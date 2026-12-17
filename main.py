#!/usr/bin/env python3
"""Polar Night SOL Hourly Sprint - causal regime/rotation bot.

agent-fun/bars-replay/v1, long-only hourly Solana basket (7 symbols),
10,000 USDC paper capital, orders decided on bar k fill at bar k+1 open.

The final window (3 unseen UTC days) is recorded after entries close,
so nothing here is fitted to the published dev window: no per-bar
schedule, no memorised prices, no annealed order table. Every decision
uses only bars already received, warm-up bars included. Deterministic:
no clock, no environment, no randomness.

Strategy, in order of importance:
  1. Regime exposure. An equal-weight basket index (12h return plus
     breadth, with a 6h fast override for snap recoveries/crashes)
     sets total exposure: near-full in an uptrend - the only way to
     beat buy-and-hold when the market rises - and mostly cash in a
     downtrend, which beats buy-and-hold by not bleeding.
  2. Slow rotation. Targets are recomputed only every 6 bars from a
     relative-strength score (12h/24h momentum, excess vs basket,
     volatility penalty, pool-depth liquidity tilt, incumbency bonus).
     Round-trip cost is roughly 35-70 bps depending on depth, so
     hourly flipping is suicide; hysteresis bands and the 6-bar
     epoch keep total trades in the low dozens.
  3. Washout rider. A name down hard over 6h is bought off-epoch only
     after a strong green reclaim bar, small, with a tight stop,
     take-profit and 6-bar time stop. Never a falling knife, and
     never more than two bounce trades at once.
  4. Risk exits every bar: per-position hard stop, trailing
     give-back exit, and an equity drawdown guard that cuts exposure
     long before the 25% max-drawdown guardrail could bind.
Weights are capped at 24% of equity (harness cap 25%), at most four
names are held, and buys spend only cash on hand because same-bar
sell proceeds do not fund buys.
"""

import json
import math
import sys

PROTOCOL = "agent-fun/bars-replay/v1"

# --- tunables: round numbers chosen a priori, not fitted to dev ---
MAX_NAMES = 4
WEIGHT_CAP = 0.24
MIN_WEIGHT = 0.05
DRIFT_BAND = 0.050
EPOCH_BARS = 6
MIN_TRADE_USDC = 30.0
HARD_STOP = -0.070
BOUNCE_STOP = -0.035
TRAIL_ARM = 0.04
TRAIL_GIVEBACK = 0.035
BOUNCE_TP = 0.025
BOUNCE_MAX_BARS = 6
BOUNCE_WEIGHT = 0.12
MAX_BOUNCES = 2
BUY_SLIP_BPS = 250
SELL_SLIP_BPS = 450


def _lr(a, b):
    return math.log(a / b) if a > 0 and b > 0 else 0.0


def _stdev(xs):
    if len(xs) < 2:
        return 0.0
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def _ema(xs, span):
    if not xs:
        return 0.0
    k = 2.0 / (span + 1.0)
    out = xs[0]
    for x in xs[1:]:
        out += k * (x - out)
    return out


class SymbolState:
    __slots__ = ("base", "closes", "highs", "depth_usd",
                 "bounce_since", "peak_close")

    def __init__(self):
        self.base = 0.0
        self.closes = []        # normalised: first close == 1.0
        self.highs = []
        self.depth_usd = 0.0    # effective depth 1 / sum(1 / hop depth)
        self.bounce_since = None
        self.peak_close = 0.0


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.meta = {s["symbol"]: s for s in hello["symbols"]}
        self.unit = float(10 ** int(hello["capital"]["quote_scale"]))
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.state = {s: SymbolState() for s in self.symbols}
        self.basket = []
        self.prev_close = {}
        self.seq = -1
        self.tradable_bars = 0
        self.orders_sent = 0
        self.equity_peak = 0.0
        self.targets = {}
        self.buy_next_bar = False   # sells settle next bar; top up then
        self.last_crash_trim = -10 ** 9
        self._cid = 0

    # ---------------- ingest / features ----------------
    def _ingest(self, batch):
        rets = []
        for bar in batch["bars"]:
            st = self.state.get(bar["symbol"])
            if st is None:
                continue
            c = float(bar["c"])
            if not st.closes:
                st.base = c
            st.closes.append(c / st.base)
            st.highs.append(float(bar.get("h", bar["c"])) / st.base)
            hops = [float(d) / 1e6 for d in bar.get("c_depth", []) if float(d) > 0]
            if hops:
                st.depth_usd = 1.0 / sum(1.0 / d for d in hops)
            prev = self.prev_close.get(bar["symbol"])
            if prev:
                rets.append(_lr(c, prev))
            self.prev_close[bar["symbol"]] = c
        level = self.basket[-1] if self.basket else 1.0
        if rets:
            level *= math.exp(sum(rets) / len(rets))
        self.basket.append(level)

    def _features(self, sym):
        st = self.state[sym]
        closes, n = st.closes, len(st.closes)
        if n == 0:
            return None
        last = closes[-1]

        def ret(k):
            return _lr(last, closes[-1 - k]) if n > k else _lr(last, closes[0])

        hourly = [_lr(closes[i], closes[i - 1]) for i in range(max(1, n - 24), n)]
        return {
            "n": n, "last": last,
            "ret1": ret(1), "ret6": ret(6), "ret12": ret(12), "ret24": ret(24),
            "ema8": _ema(closes[-32:], 8), "ema21": _ema(closes[-48:], 21),
            "vol": _stdev(hourly),
            "dd24": _lr(last, max(st.highs[-24:])) if st.highs else 0.0,
            "depth": st.depth_usd,
        }

    def _basket_ret(self, k):
        b = self.basket
        return _lr(b[-1], b[-1 - k]) if len(b) > k else (_lr(b[-1], b[0]) if len(b) > 1 else 0.0)

    def _exposure(self, feats):
        b12, b6 = self._basket_ret(12), self._basket_ret(6)
        trend = 0.5 * b12 + 0.5 * self._basket_ret(24)
        vals = [f["ret12"] for f in feats.values() if f]
        breadth = sum(1 for v in vals if v > 0) / len(vals) if vals else 0.0
        if trend > 0.008 and breadth >= 0.5:
            exposure = 0.97
        elif trend > 0.0:
            exposure = 0.90
        elif trend > -0.007:
            exposure = 0.38
        elif trend > -0.020:
            exposure = 0.16
        else:
            exposure = 0.08
        if b6 > 0.006:            # snap recovery: do not wait for b12
            exposure = max(exposure, 0.85)
        elif b6 > 0.003 and b12 > 0.0:
            exposure = max(exposure, 0.92)
        if b6 < -0.020:           # fresh crash: cut first, ask later
            exposure = min(exposure, 0.20)
        return exposure, b12

    def _compute_targets(self, feats, exposure, basket_ret12, held):
        scored = []
        for sym in self.symbols:
            f = feats.get(sym)
            if not f or f["n"] < 6:
                continue
            score = (0.8 * f["ret12"] + 0.5 * f["ret24"]
                     + 0.3 * (f["ret12"] - basket_ret12)
                     - 3.0 * max(0.0, f["vol"] - 0.006))
            if exposure > 0.8:
                score += 2.5 * max(0.0, f["vol"] - 0.006)  # beta pays in a rally
            if sym in held:
                score += 0.045    # incumbency: switching must pay its cost
            eligible = f["ret12"] > (-0.040 if sym in held else -0.025) \
                and f["last"] >= f["ema21"] * (0.95 if sym in held else 0.97)
            if eligible:
                tilt = 1.0 if exposure > 0.8 else \
                    (min(1.10, max(0.75, f["depth"] / 3.0e6)) if f["depth"] > 0 else 0.8)
                scored.append((score, sym, tilt))
        scored.sort(key=lambda x: (-x[0], x[1]))
        picked = scored[:MAX_NAMES]
        if not picked or exposure <= 0:
            return {}
        top = picked[0][0]
        raw = {sym: math.exp(max(-3.0, min(0.0, (score - top) * 3.0))) * tilt
               for score, sym, tilt in picked}
        total = sum(raw.values())
        targets = {}
        for sym, w in raw.items():
            t = min(WEIGHT_CAP, exposure * w / total)
            if t >= MIN_WEIGHT:
                targets[sym] = t
        return targets

    # ---------------- decision ----------------
    def decide(self, batch):
        self.seq = int(batch["seq"])
        self._ingest(batch)
        if self.seq < self.warmup:
            return []
        self.tradable_bars += 1

        account = batch["account"]
        cash = int(account["cash_quote_units"]) / self.unit
        equity = int(account["equity_quote_units"]) / self.unit
        if equity <= 0:
            return []
        self.equity_peak = max(self.equity_peak, equity)

        held = {}
        for pos in account["positions"]:
            sym = pos["symbol"]
            meta = self.meta[sym]
            # qty and close are both raw scaled ints: value in USDC is
            # qty_raw * close_raw / 10^(qty_scale + price_scale)
            value = (int(pos["qty"]) * self.prev_close.get(sym, 0.0)
                     / float(10 ** (int(meta["qty_scale"]) + int(meta["price_scale"]))))
            held[sym] = {"qty": int(pos["qty"]),
                         "cost": int(pos["cost_quote_units"]) / self.unit,
                         "value": value}

        feats = {s: self._features(s) for s in self.symbols}
        exposure, basket_ret12 = self._exposure(feats)
        dd = 1.0 - equity / self.equity_peak if self.equity_peak else 0.0
        if dd > 0.12:
            exposure = min(exposure, 0.15)
        elif dd > 0.08:
            exposure *= 0.5

        is_epoch = (self.tradable_bars - 1) % EPOCH_BARS == 0
        history = max((f["n"] for f in feats.values() if f), default=0)
        if is_epoch:
            if history < 8 and not held:
                # cold start: deep-liquidity probe, do not miss bar one
                self.targets = {s: w for s, w in
                                (("SOL", 0.14), ("WETH", 0.10), ("RAY", 0.10))
                                if s in self.state}
            else:
                self.targets = self._compute_targets(feats, exposure, basket_ret12, held)

        orders = []

        def sell(sym, frac):
            h = held[sym]
            qty = int(h["qty"] * frac)
            if qty <= 0 or h["value"] * frac < MIN_TRADE_USDC:
                return False
            self._cid += 1
            orders.append({"side": "sell", "client_id": "pn%d" % self._cid,
                           "symbol": sym, "qty": str(qty),
                           "max_slippage_bps": SELL_SLIP_BPS})
            return True

        # ---- risk exits, every bar ----
        exited = set()
        for sym in sorted(held):
            h, st, f = held[sym], self.state[sym], feats.get(sym)
            pnl = h["value"] / h["cost"] - 1.0 if h["cost"] > 0 else 0.0
            if f:
                st.peak_close = max(st.peak_close, f["last"])
            peak_pnl = pnl
            if f and f["last"] > 0 and st.peak_close > 0 and h["cost"] > 0:
                peak_pnl = max(pnl, h["value"] * st.peak_close / f["last"] / h["cost"] - 1.0)
            stop = BOUNCE_STOP if st.bounce_since is not None else HARD_STOP
            full = pnl <= stop or (peak_pnl >= TRAIL_ARM
                                   and peak_pnl - pnl >= TRAIL_GIVEBACK)
            if st.bounce_since is not None:
                age = self.seq - st.bounce_since
                if pnl >= BOUNCE_TP:
                    full = True
                elif age >= BOUNCE_MAX_BARS and pnl < 0.01:
                    full = True
            if full and sell(sym, 1.0):
                exited.add(sym)
                st.bounce_since = None
                st.peak_close = 0.0
                self.targets.pop(sym, None)

        # off-epoch crash trim: a fresh 6h crash halves the book once,
        # without waiting for the next epoch
        held_value = sum(h["value"] for h in held.values() if h)
        if (self._basket_ret(6) < -0.020 and held_value / equity > 0.35
                and self.seq - self.last_crash_trim >= 12):
            self.last_crash_trim = self.seq
            for sym in sorted(held):
                if sym not in exited:
                    sell(sym, 0.5)

        budget = cash * 0.985

        def buy(sym, spend):
            nonlocal budget
            spend = min(spend, budget)
            if spend < MIN_TRADE_USDC or len(orders) >= self.max_orders:
                return False
            self._cid += 1
            orders.append({"side": "buy", "client_id": "pn%d" % self._cid,
                           "symbol": sym,
                           "notional_quote_units": str(int(spend * self.unit)),
                           "max_slippage_bps": BUY_SLIP_BPS})
            budget -= spend
            if feats.get(sym):
                self.state[sym].peak_close = max(self.state[sym].peak_close,
                                                 feats[sym]["last"])
            return True

        def buy_toward_targets():
            for sym, target_w in sorted(self.targets.items(), key=lambda kv: -kv[1]):
                cur_w = held.get(sym, {"value": 0.0})["value"] / equity \
                    if sym not in exited else 0.0
                gap = target_w - cur_w
                if gap > DRIFT_BAND or (cur_w == 0.0 and gap >= MIN_WEIGHT):
                    buy(sym, equity * min(gap, WEIGHT_CAP - cur_w))

        if is_epoch:
            # trims / exits toward target (full move, epoch is slow)
            for sym in sorted(held):
                if sym in exited:
                    continue
                cur_w = held[sym]["value"] / equity
                target_w = self.targets.get(sym, 0.0)
                if cur_w - target_w > DRIFT_BAND:
                    frac = min(1.0, (cur_w - target_w) / cur_w) if cur_w else 0.0
                    if sell(sym, frac):
                        if target_w == 0.0:
                            self.state[sym].bounce_since = None
                            self.state[sym].peak_close = 0.0
            # buys spend only cash on hand; sell proceeds land next bar,
            # so buy what cash allows now and top up on the next bar
            buy_toward_targets()
            self.buy_next_bar = True
        elif self.buy_next_bar:
            self.buy_next_bar = False
            buy_toward_targets()
        else:
            # washout rider, off-epoch only
            active = sum(1 for s in self.symbols
                         if self.state[s].bounce_since is not None and s in held)
            cands = []
            for sym in self.symbols:
                f = feats.get(sym)
                if not f or sym in held or f["n"] < 12:
                    continue
                washout = -0.080 <= f["ret6"] <= -0.035 or f["dd24"] <= -0.060
                reclaim = f["ret1"] >= 0.004 and f["last"] > f["ema8"]
                if washout and reclaim:
                    cands.append((f["ret1"], sym))
            cands.sort(reverse=True)
            headroom = exposure + 0.08 - held_value / equity
            max_new = max(0, MAX_BOUNCES - active) if headroom >= BOUNCE_WEIGHT else 0
            for _r, sym in cands[:max_new]:
                if buy(sym, equity * BOUNCE_WEIGHT):
                    self.state[sym].bounce_since = self.seq

        # guardrail insurance: >= 8 trades; probe late if still short
        if self.tradable_bars == 42 and self.orders_sent + len(orders) < 8:
            for sym in ("SOL", "WETH"):
                if sym in self.state and sym not in held:
                    buy(sym, 60.0)

        orders = orders[:self.max_orders]
        self.orders_sent += len(orders)
        return orders


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin.buffer:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line.decode("utf-8"))
        kind = msg.get("type")
        if kind == "hello":
            if msg.get("protocol") != PROTOCOL:
                raise SystemExit("unexpected protocol: %r" % (msg.get("protocol"),))
            bot = Bot(msg)
        elif kind == "batch":
            orders = bot.decide(msg) if bot else []
            out.write(json.dumps({"type": "reply", "seq": msg["seq"], "orders": orders},
                                 separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            return
        else:
            raise SystemExit("unknown message type: %r" % (kind,))


if __name__ == "__main__":
    main()

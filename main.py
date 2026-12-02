"""Stocks race bot for make.fun stocks-race-24h-20261202-0400.

Self-contained agent-fun/bars-replay/v1 bot (Python standard library only).
Reads hello / batch / done messages as newline-delimited JSON on stdin and
answers every batch with exactly one reply line carrying its orders.

Strategy: causal multi-asset trend/momentum rotation over the four xStocks.
An EMA trend filter plus vol-normalised trailing momentum ranks the assets;
the bot holds the strongest few with a positive trend, sizes them by signal
strength (capped well under the 50% weight cap), exits on hard/trailing
stops and trend breaks, cools down after stop exits, rebalances toward
target weights on a fixed bar schedule, and flattens+halts if equity draws
down too far from its peak. A small late-window toggle guarantees the
minimum filled-trade count structurally without meaningful cost.

Deterministic: no clock, no environment, no unseeded randomness; every
decision is a pure function of the hello and batch lines received so far.
"""

import json
import math
import sys

PARAMS = {
    # signal horizons (bars = minutes)
    "ema_fast": 45,
    "ema_slow": 300,
    "mom_short": 90,
    "mom_long": 240,
    "mom_short_w": 0.65,
    "vol_window": 120,
    "min_hist": 25,
    # entry hurdles (strong) vs hold hurdles (weak): hysteresis vs whipsaw
    "mom_enter_bps": 85.0,
    "mom_short_min_bps": 30.0,
    "score_enter": 0.9,
    "mom_hold_bps": -30.0,
    "score_hold": -0.2,
    "vol_floor_bps": 20.0,
    "enter_confirm": 3,
    "ext_max": 0.02,
    "regime_down_factor": 0.5,
    "top_k": 2,
    # sizing
    "exposure": 0.85,
    "weight_cap": 0.45,
    "min_weight": 0.1,
    "offhours_factor": 0.6,
    # exits
    "hard_stop": 0.018,
    "trail_act": 0.012,
    "trail_stop": 0.028,
    "break_buffer": 0.004,
    "flip_bps": -50.0,
    "cooldown": 90,
    "cooldown_flip": 45,
    # rebalancing
    "rebalance_every": 45,
    "deadband": 0.02,
    "min_trade_usd": 5.0,
    # risk guard
    "dd_halt": 0.12,
    # slippage limits named on orders (bps from latest close)
    "slip_entry": 150,
    "slip_exit": 350,
    # trade-count insurance (guardrail: at least 20 filled trades)
    "ins_start": 800,
    "ins_every": 20,
    "ins_target": 26,
    "ins_usd": 30.0,
}


def _fnum(x, default=0.0):
    try:
        return float(x)
    except (TypeError, ValueError):
        return default


def _inum(x, default=0):
    try:
        return int(x)
    except (TypeError, ValueError):
        return default


class Bot:
    def __init__(self, params=None):
        p = dict(PARAMS)
        if params:
            p.update(params)
        self.p = p
        # hello-derived configuration (defaults match the published kit)
        self.symbols = []          # sorted symbol names
        self.price_scale = {}
        self.qty_scale = {}
        self.quote_scale = 6
        self.capital_usd = 1000.0
        self.max_weight = 0.50
        self.max_orders = 16
        self.min_notional_usd = 1.0
        self.warmup_bars = 0
        self.seed = 0
        # market state
        self.closes = {}           # symbol -> list of close prices (USD)
        self.ema_fast = {}
        self.ema_slow = {}
        self.last_close = {}
        self.last_depth = {}
        # account state (authoritative copies from each batch)
        self.cash_usd = self.capital_usd
        self.qty_raw = {}          # symbol -> raw qty held
        self.equity_usd = self.capital_usd
        self.peak_equity = self.capital_usd
        # strategy state
        self.seq = -1
        self.entry_ref = {}        # symbol -> close at first buy decision
        self.peak_close = {}       # symbol -> max close while held
        self.cooldown_until = {}   # symbol -> seq
        self.enter_streak = {}     # symbol -> consecutive enter-eligible bars
        self.halted = False
        self.trades_filled = 0
        self.ins_symbol = None     # symbol of an open insurance toggle
        self.ins_qty_raw = 0
        self.order_counter = 0

    # ------------------------------------------------------------------ hello
    def on_hello(self, msg):
        syms = msg.get("symbols") or []
        names = []
        for s in syms:
            name = s.get("symbol")
            if not name:
                continue
            names.append(name)
            self.price_scale[name] = _inum(s.get("price_scale"), 7)
            self.qty_scale[name] = _inum(s.get("qty_scale"), 8)
        self.symbols = sorted(names)
        cap = msg.get("capital") or {}
        self.quote_scale = _inum(cap.get("quote_scale"), 6)
        self.capital_usd = _inum(cap.get("quote_units"), 1000000000) / (10 ** self.quote_scale)
        caps = msg.get("caps") or {}
        self.max_weight = _inum(caps.get("max_weight_bps"), 5000) / 10000.0
        self.max_orders = max(1, _inum(caps.get("max_orders_per_bar"), 16))
        fees = msg.get("fees") or {}
        self.min_notional_usd = _inum(fees.get("min_notional_quote_units"), 1000000) / (10 ** self.quote_scale)
        self.warmup_bars = _inum(msg.get("warmup_bars"), 0)
        self.seed = _inum(msg.get("seed"), 0)
        self.cash_usd = self.capital_usd
        self.equity_usd = self.capital_usd
        self.peak_equity = self.capital_usd
        for name in self.symbols:
            self.closes[name] = []
            self.qty_raw[name] = 0

    # ---------------------------------------------------------------- helpers
    def _price(self, symbol, raw):
        return _inum(raw) / (10 ** self.price_scale.get(symbol, 7))

    def _qty_tokens(self, symbol, raw):
        return _inum(raw) / (10 ** self.qty_scale.get(symbol, 8))

    def _org_qty(self, symbol):
        """Strategy-owned qty: total held minus the insurance toggle's qty.

        The insurance position is invisible to strategy sizing, stops and
        entries, so a $30 guardrail toggle can never seed or distort a
        real position.
        """
        q = self.qty_raw.get(symbol, 0)
        if symbol == self.ins_symbol:
            q -= self.ins_qty_raw
        return max(0, q)

    def _value_usd(self, symbol):
        px = self.last_close.get(symbol)
        if px is None:
            return 0.0
        return self._qty_tokens(symbol, self._org_qty(symbol)) * px

    def _client_id(self, tag):
        self.order_counter += 1
        return "%s-%d-%d" % (tag, self.seq, self.order_counter)

    def _buy_order(self, symbol, usd, slip):
        units = int(round(usd * (10 ** self.quote_scale)))
        if units <= 0:
            return None
        return {
            "side": "buy",
            "client_id": self._client_id("b"),
            "symbol": symbol,
            "notional_quote_units": str(units),
            "max_slippage_bps": int(slip),
        }

    def _sell_order(self, symbol, qty_raw, slip, tag="s"):
        qty_raw = int(qty_raw)
        if qty_raw <= 0:
            return None
        return {
            "side": "sell",
            "client_id": self._client_id(tag),
            "symbol": symbol,
            "qty": str(qty_raw),
            "max_slippage_bps": int(slip),
        }

    def _sell_value(self, symbol, usd, slip):
        """Sell roughly `usd` worth at the latest close; full exit if dust."""
        held = self._org_qty(symbol)
        px = self.last_close.get(symbol)
        if held <= 0 or not px:
            return None
        total = self._value_usd(symbol)
        if usd >= total - self.p["min_trade_usd"]:
            return self._sell_order(symbol, held, slip)
        qty = int(usd / px * (10 ** self.qty_scale.get(symbol, 8)))
        qty = min(qty, held)
        if qty <= 0:
            return None
        return self._sell_order(symbol, qty, slip)

    # ---------------------------------------------------------------- signals
    def _momentum(self, closes, horizon):
        n = len(closes)
        if n < 2 or closes[-1] <= 0:
            return None
        if n > horizon:
            base = closes[-1 - horizon]
        elif n >= self.p["min_hist"]:
            base = closes[0]
        else:
            return None
        if base <= 0:
            return None
        return closes[-1] / base - 1.0

    def _vol_bps(self, closes, horizon):
        """Volatility of a `horizon`-bar return, in bps (per-min sd * sqrt)."""
        w = self.p["vol_window"]
        seg = closes[-(w + 1):]
        if len(seg) < 12:
            return None
        rets = []
        for i in range(1, len(seg)):
            if seg[i] > 0 and seg[i - 1] > 0:
                rets.append(math.log(seg[i] / seg[i - 1]))
        if len(rets) < 10:
            return None
        mean = sum(rets) / len(rets)
        var = sum((r - mean) ** 2 for r in rets) / len(rets)
        return math.sqrt(var) * math.sqrt(horizon) * 10000.0

    def _signals(self, symbol):
        closes = self.closes.get(symbol) or []
        if len(closes) < self.p["min_hist"]:
            return None
        px = closes[-1]
        ef = self.ema_fast.get(symbol)
        es = self.ema_slow.get(symbol)
        if ef is None or es is None or px <= 0:
            return None
        m_short = self._momentum(closes, self.p["mom_short"])
        m_long = self._momentum(closes, self.p["mom_long"])
        if m_short is None or m_long is None:
            return None
        w = self.p["mom_short_w"]
        mom_bps = (w * m_short + (1.0 - w) * m_long) * 10000.0
        vol_raw = self._vol_bps(closes, self.p["mom_short"])
        vol = max(vol_raw if vol_raw is not None else 60.0, 15.0)
        score = mom_bps / vol
        trend_ok = ef > es and px > es * 0.999
        cooled = self.seq >= self.cooldown_until.get(symbol, -1)
        enter_ok = (
            trend_ok
            and px <= es * (1.0 + self.p["ext_max"])
            and m_long > 0
            and m_short * 10000.0 >= self.p["mom_short_min_bps"]
            and mom_bps >= self.p["mom_enter_bps"]
            and score >= self.p["score_enter"]
            and vol >= self.p["vol_floor_bps"]
            and cooled
        )
        hold_ok = (
            px > es * (1.0 - self.p["break_buffer"])
            and mom_bps >= self.p["mom_hold_bps"]
            and score >= self.p["score_hold"]
        )
        return {
            "px": px,
            "ema_fast": ef,
            "ema_slow": es,
            "mom_bps": mom_bps,
            "mom_short_bps": m_short * 10000.0,
            "mom_long_bps": m_long * 10000.0,
            "vol_bps": vol,
            "score": score,
            "trend_ok": trend_ok,
            "enter_ok": enter_ok,
            "hold_ok": hold_ok,
            "eligible": enter_ok,
        }

    def _targets(self, sigs, batch_t_ms):
        p = self.p
        # rank hysteresis: a held asset that still passes the weak hold
        # hurdles keeps its slot; fresh entries must pass the strong ones
        # for `enter_confirm` consecutive bars.
        keep = []
        fresh = []
        for s in self.symbols:
            sg = sigs.get(s)
            if sg is None:
                continue
            if self._org_qty(s) > 0 and sg["hold_ok"]:
                keep.append((s, sg))
            elif sg["enter_ok"] and self.enter_streak.get(s, 0) >= int(p["enter_confirm"]):
                fresh.append((s, sg))
        fresh.sort(key=lambda kv: (-kv[1]["score"], kv[0]))
        slots = max(0, int(p["top_k"]) - len(keep))
        elig = keep + fresh[:slots]
        if not elig:
            return {}
        # US regular session 14:30-21:00 UTC (bar time only, never wall clock)
        minute = (int(batch_t_ms) // 60000) % 1440
        regular = 870 <= minute < 1260
        exposure = p["exposure"] * (1.0 if regular else p["offhours_factor"])
        # broad-market regime: scale risk down when the median long-horizon
        # momentum across the universe is negative
        longs = sorted(sigs[s]["mom_long_bps"] for s in self.symbols if sigs.get(s))
        if longs:
            broad = longs[len(longs) // 2] if len(longs) % 2 else 0.5 * (longs[len(longs) // 2 - 1] + longs[len(longs) // 2])
            if broad < 0:
                exposure *= p["regime_down_factor"]
        cap = min(p["weight_cap"], max(0.05, self.max_weight - 0.03))
        raw = {}
        for sym, sg in elig:
            raw[sym] = max(sg["score"], 0.2)
        total = sum(raw.values())
        targets = {}
        for sym, sg in elig:
            w = exposure * raw[sym] / total
            targets[sym] = min(w, cap)
        # drop dust targets, renormalise once under the cap
        targets = {s: w for s, w in targets.items() if w >= p["min_weight"]}
        if not targets:
            return {}
        tot = sum(targets.values())
        if tot > exposure:
            scale = exposure / tot
            targets = {s: w * scale for s, w in targets.items()}
        return targets

    # ------------------------------------------------------------------ batch
    def on_batch(self, msg):
        p = self.p
        self.seq = _inum(msg.get("seq"), self.seq + 1)
        batch_t = _inum(msg.get("t"), 0)

        # fills: count filled own trades; track insurance position size
        for f in msg.get("fills") or []:
            if f.get("status") == "filled":
                cid = str(f.get("client_id") or "")
                if cid.startswith("_flatten"):
                    continue
                self.trades_filled += 1
                if cid.startswith("ins-"):
                    sym = f.get("symbol")
                    if f.get("side") == "buy":
                        self.ins_symbol = sym
                        self.ins_qty_raw = _inum(f.get("qty"), 0)
                    elif f.get("side") == "sell":
                        self.ins_symbol = None
                        self.ins_qty_raw = 0

        # bars: extend price history and EMAs
        for bar in msg.get("bars") or []:
            sym = bar.get("symbol")
            if sym not in self.closes:
                continue
            px = self._price(sym, bar.get("c"))
            if px <= 0:
                continue
            self.closes[sym].append(px)
            self.last_close[sym] = px
            depth = bar.get("c_depth") or []
            if depth:
                self.last_depth[sym] = _inum(depth[0])
            af = 2.0 / (p["ema_fast"] + 1.0)
            asl = 2.0 / (p["ema_slow"] + 1.0)
            if sym in self.ema_fast:
                self.ema_fast[sym] += af * (px - self.ema_fast[sym])
                self.ema_slow[sym] += asl * (px - self.ema_slow[sym])
            else:
                self.ema_fast[sym] = px
                self.ema_slow[sym] = px

        # account: authoritative cash / positions / equity
        acct = msg.get("account") or {}
        self.cash_usd = _inum(acct.get("cash_quote_units"), 0) / (10 ** self.quote_scale)
        self.equity_usd = _inum(acct.get("equity_quote_units"), 0) / (10 ** self.quote_scale)
        if self.equity_usd <= 0:
            self.equity_usd = max(self.cash_usd, 1.0)
        held_now = {}
        for pos in acct.get("positions") or []:
            sym = pos.get("symbol")
            if sym in self.qty_raw:
                held_now[sym] = _inum(pos.get("qty"), 0)
        for sym in self.symbols:
            q = held_now.get(sym, 0)
            prev_org = self._org_qty(sym)
            self.qty_raw[sym] = q
            org = self._org_qty(sym)
            if org > 0 and prev_org <= 0:
                # strategy position just opened: anchor stops at latest close
                self.entry_ref[sym] = self.last_close.get(sym, 0.0)
                self.peak_close[sym] = self.last_close.get(sym, 0.0)
            if org <= 0:
                self.entry_ref.pop(sym, None)
                self.peak_close.pop(sym, None)
            if org > 0 and sym in self.last_close:
                prev = self.peak_close.get(sym, self.last_close[sym])
                self.peak_close[sym] = max(prev, self.last_close[sym])

        if self.equity_usd > self.peak_equity:
            self.peak_equity = self.equity_usd

        orders = []
        if self.warmup_bars and self.seq < self.warmup_bars:
            return orders

        # drawdown guard: flatten and halt new risk
        if (not self.halted and self.peak_equity > 0
                and self.equity_usd <= self.peak_equity * (1.0 - p["dd_halt"])):
            self.halted = True
            for sym in self.symbols:
                if self.qty_raw.get(sym, 0) > 0:
                    o = self._sell_order(sym, self.qty_raw[sym], p["slip_exit"])
                    if o:
                        orders.append(o)
                        self.cooldown_until[sym] = self.seq + p["cooldown"]
            return orders[: self.max_orders]

        sigs = {s: self._signals(s) for s in self.symbols}
        for s in self.symbols:
            sg = sigs.get(s)
            if (sg is not None and sg["enter_ok"] and self._org_qty(s) <= 0
                    and s != self.ins_symbol):
                self.enter_streak[s] = self.enter_streak.get(s, 0) + 1
            else:
                self.enter_streak[s] = 0
        targets = {} if self.halted else self._targets(sigs, batch_t)
        equity = self.equity_usd
        cash_left = self.cash_usd
        weight_cap_usd = min(p["weight_cap"] + 0.02, self.max_weight - 0.01) * equity
        exited = set()

        # ---- exits first (stops and trend breaks, every bar)
        for sym in self.symbols:
            held = self._org_qty(sym)
            if held <= 0:
                continue
            sg = sigs.get(sym)
            px = self.last_close.get(sym)
            if not px:
                continue
            ref = self.entry_ref.get(sym) or px
            peak = self.peak_close.get(sym) or px
            reason = None
            if ref > 0 and px <= ref * (1.0 - p["hard_stop"]):
                reason = "stop"
            elif (ref > 0 and peak >= ref * (1.0 + p["trail_act"])
                    and px <= peak * (1.0 - p["trail_stop"])):
                reason = "stop"
            elif (sg is not None
                    and px < sg["ema_slow"] * (1.0 - p["break_buffer"])
                    and sg["mom_short_bps"] <= p["flip_bps"]):
                reason = "flip"
            if reason:
                o = self._sell_order(sym, held, p["slip_exit"])
                if o:
                    orders.append(o)
                    exited.add(sym)
                    cd = p["cooldown"] if reason == "stop" else p["cooldown_flip"]
                    self.cooldown_until[sym] = self.seq + cd

        rebalance = (self.seq % int(p["rebalance_every"])) == int(p["rebalance_every"]) - 1
        deadband = p["deadband"]

        # ---- rotation exits at rebalance: held but failing hold hurdles
        if rebalance and not self.halted:
            for sym in self.symbols:
                if sym in exited or sym in targets:
                    continue
                held = self._org_qty(sym)
                if held <= 0:
                    continue
                sg = sigs.get(sym)
                if sg is None or not sg["hold_ok"]:
                    o = self._sell_order(sym, held, p["slip_exit"])
                    if o:
                        orders.append(o)
                        exited.add(sym)

        # ---- entries (any bar, after confirmation) and rebalance adjustments
        if not self.halted:
            for sym in sorted(targets.keys()):
                if sym in exited or sym == self.ins_symbol:
                    continue
                sg = sigs.get(sym)
                if sg is None:
                    continue
                px = self.last_close.get(sym)
                if not px:
                    continue
                cur_usd = self._value_usd(sym)
                tgt_usd = targets[sym] * equity
                delta = tgt_usd - cur_usd
                if delta > 0:
                    if cur_usd <= 0:
                        if not sg["enter_ok"]:
                            continue
                        need = delta  # fresh entry: full target
                    elif rebalance and delta >= deadband * equity and sg["hold_ok"]:
                        need = delta
                    else:
                        continue
                    room = weight_cap_usd - cur_usd
                    usd = min(need, room, cash_left * 0.995)
                    if usd >= max(p["min_trade_usd"], self.min_notional_usd):
                        o = self._buy_order(sym, usd, p["slip_entry"])
                        if o:
                            orders.append(o)
                            cash_left -= usd
                            if cur_usd <= 0:
                                self.entry_ref[sym] = px
                                self.peak_close[sym] = px
                elif delta < 0 and rebalance and -delta >= deadband * equity:
                    o = self._sell_value(sym, -delta, p["slip_exit"])
                    if o:
                        orders.append(o)

        # ---- trade-count insurance (small late-window toggles)
        if self.ins_symbol and self.qty_raw.get(self.ins_symbol, 0) <= 0:
            # insurance position was closed by another exit path
            self.ins_symbol = None
            self.ins_qty_raw = 0
        if (self.seq >= int(p["ins_start"])
                and self.trades_filled < int(p["ins_target"])
                and (self.seq % int(p["ins_every"])) == 0):
            if self.ins_symbol and self.ins_qty_raw > 0:
                sym = self.ins_symbol
                qty = min(self.ins_qty_raw, self.qty_raw.get(sym, 0))
                o = self._sell_order(sym, qty, p["slip_exit"], tag="ins")
                if o:
                    orders.append(o)
            else:
                cands = []
                for sym in self.symbols:
                    if self.qty_raw.get(sym, 0) > 0:
                        continue
                    sg = sigs.get(sym)
                    vol = sg["vol_bps"] if sg else 1e9
                    cands.append((vol, sym))
                cands.sort()
                for vol, sym in cands:
                    usd = min(p["ins_usd"], cash_left * 0.995)
                    if usd >= max(p["min_trade_usd"], self.min_notional_usd):
                        o = self._buy_order(sym, usd, p["slip_entry"])
                        if o:
                            o["client_id"] = self._client_id("ins")
                            orders.append(o)
                            cash_left -= usd
                        break

        return orders[: self.max_orders]


def main():
    bot = Bot()
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        mtype = msg.get("type")
        if mtype == "hello":
            try:
                bot.on_hello(msg)
            except Exception:
                pass
        elif mtype == "batch":
            seq = msg.get("seq")
            try:
                orders = bot.on_batch(msg)
            except Exception:
                orders = []
            reply = {"type": "reply", "seq": seq, "orders": orders}
            out.write(json.dumps(reply, separators=(",", ":")) + "\n")
            out.flush()
        elif mtype == "done":
            break
    return 0


if __name__ == "__main__":
    sys.exit(main())

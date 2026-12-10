"""Arbitrage bot: PAPER ONLY. It holds no exchange keys and places no orders.

Three jobs, all math:
  mine vs buy   what 1 PEARL costs to mine here (learned hashrate x learned watts x your power price) vs what it
                sells for; a log-linear trend on network hashrate forecasts the next 7 days.
  price gaps    PEARL on MEXC / Gate / Kraken / Coinbase. A gap counts only after taker fees and a withdrawal cost,
                and only if it's unusual for that pair (z-score from memory). Paper fills use the NEXT poll's prices,
                so a gap that vanishes before you could act scores its real (often negative) result.
  funding carry own a coin + short its Hyperliquid perpetual; enter/exit on an EWMA forecast of funding.
Self-evolving: nightly, gap and carry thresholds are re-tuned on memory with brain.walk_forward (kept only if they
also win on the newest 30%).
"""
from __future__ import annotations

import itertools
import json
import math
import time

import brain

HL = "https://api.hyperliquid.xyz/info"
LEDGER = brain.MEM_DIR / "ledger.jsonl"
CARRY_FEE = 0.001 + 0.00045  # one switch: spot taker + Hyperliquid perp taker
DEFAULT_CARRY = ["BTC", "ETH", "SOL", "XRP", "DOGE", "AVAX", "LINK", "LTC"]
EVENT_CAP = 8000


def _mexc():
    d = brain.http_json("https://api.mexc.com/api/v3/ticker/bookTicker?symbol=PEARLUSDT")
    return float(d["bidPrice"]), float(d["bidQty"]), float(d["askPrice"]), float(d["askQty"])


def _gate():
    d = brain.http_json("https://api.gateio.ws/api/v4/spot/tickers?currency_pair=PEARL_USDT")[0]
    return float(d["highest_bid"]), float(d["highest_size"]), float(d["lowest_ask"]), float(d["lowest_size"])


def _kraken():
    v = next(iter(brain.http_json("https://api.kraken.com/0/public/Ticker?pair=PEARLUSD")["result"].values()))
    return float(v["b"][0]), float(v["b"][2]), float(v["a"][0]), float(v["a"][2])


def _coinbase():
    d = brain.http_json("https://api.exchange.coinbase.com/products/PEARL-USD/book?level=1")
    return float(d["bids"][0][0]), float(d["bids"][0][1]), float(d["asks"][0][0]), float(d["asks"][0][1])


# name: (ticker fn, default taker fee). Fees are rough defaults; set yours in config.json "fees". USDT counted as USD.
EXCHANGES = {"mexc": (_mexc, 0.001), "gate": (_gate, 0.002), "kraken": (_kraken, 0.004), "coinbase": (_coinbase, 0.006)}


# ---------------------------------------------------------------- pure math (tested in selftest.py)
def coins_per_th_day(nethash_hs: float, block_time_s: float, block_reward: float, fee_frac: float) -> float:
    """Your share of the network x blocks per day x reward, after pool + miner fees."""
    return 1e12 / nethash_hs * 86400 / block_time_s * block_reward * (1 - fee_frac)


def gap(buy: dict, sell: dict, size_usd: float, fee_buy: float, fee_sell: float, withdraw_usd: float) -> tuple[float, float]:
    """Buy at one exchange's ask, sell at another's bid, top of book only. Returns (usd traded, net profit)."""
    usd = min(size_usd, buy["ask"] * buy["ask_qty"], sell["bid"] * sell["bid_qty"])
    if usd <= 0 or buy["ask"] <= 0:
        return 0.0, 0.0
    return usd, usd / buy["ask"] * sell["bid"] * (1 - fee_sell) - usd * (1 + fee_buy) - withdraw_usd


def gap_score(events: list, s: dict) -> float:
    """Paper P&L of the events a setting would have traded. Event: [t, pair, net_seen, z, net_next]."""
    return sum(e[4] for e in events if e[2] >= s["gap_min_usd"] and e[3] >= s["gap_min_z"])


def carry_step(pos: dict, f_hourly: float, forecast: float, s: dict, notional: float) -> float:
    """One hour of carry. Returns this hour's P&L (funding earned minus any switch fee)."""
    pnl = f_hourly * notional if pos["in"] else 0.0
    if not pos["in"] and forecast >= s["carry_enter"]:
        pos["in"], pos["trades"] = True, pos.get("trades", 0) + 1
        pnl -= notional * CARRY_FEE
    elif pos["in"] and forecast < s["carry_exit"]:
        pos["in"] = False
        pnl -= notional * CARRY_FEE
    return pnl


def carry_score(events: list, s: dict, notional: float = 1000.0) -> float:
    """Simulate every coin through its own funding history. Event: [t, coin, hourly_rate]."""
    pos, fc, total = {}, {}, 0.0
    for _, coin, f in events:
        fc[coin] = brain.ewma(fc.get(coin), f * 8760, s["carry_alpha"])
        total += carry_step(pos.setdefault(coin, {"in": False}), f, fc[coin], s, notional)
    return total - sum(notional * CARRY_FEE for p in pos.values() if p["in"])  # close what's still open


# ---------------------------------------------------------------- the live bot
class Arb:
    def __init__(self, cfg: dict, alert, trader=None):
        self.cfg, self.alert, self.trader = cfg, alert, trader
        self.live_log: list = []
        self.books: dict = {}
        self.pending: list = []
        self.econ: dict = {}
        self.fees = {k: v[1] for k, v in EXCHANGES.items()} | cfg.get("fees", {})
        self.low_hours = 0

    def notes(self) -> dict:
        return brain.MEM["notes"]

    def ledger(self, row: dict) -> None:
        n = self.notes()
        n[f"paper_{row['kind']}"] = n.get(f"paper_{row['kind']}", 0.0) + row["pnl"]
        with open(LEDGER, "a", encoding="utf8") as f:
            f.write(json.dumps({"t": round(time.time()), **row}) + "\n")

    # --- price gaps (every minute) ------------------------------------
    def poll_gaps(self) -> None:
        books = {}
        for name in self.cfg.get("exchanges", list(EXCHANGES)):
            if name not in EXCHANGES or brain.flagged("skip_exchange", name):
                continue
            try:
                b, bq, a, aq = EXCHANGES[name][0]()
                books[name] = {"bid": b, "bid_qty": bq, "ask": a, "ask_qty": aq, "t": time.time()}
            except Exception:
                pass  # one exchange down never stops the rest
        self.books = books
        if not books:
            return
        brain.remember("price", max(b["bid"] for b in books.values()))
        size, wd = float(self.cfg.get("arb_trade_usd", 200)), float(self.cfg.get("withdraw_cost_usd", 1.0))
        s, n = brain.MEM["settings"], self.notes()
        events = n.setdefault("gap_events", [])
        for p in self.pending:  # settle last minute's sightings at today's prices
            bx, sx = p["pair"].split(">")
            if bx in books and sx in books:
                net_next = gap(books[bx], books[sx], size, self.fees[bx], self.fees[sx], wd)[1]
                events.append([p["t"], p["pair"], p["net"], p["z"], net_next])
                if p["signal"]:
                    self.ledger({"kind": "gaps", "pair": p["pair"], "seen": round(p["net"], 2), "pnl": round(net_next, 2)})
        del events[:-EVENT_CAP]
        self.pending, best = [], None
        paused = brain.flagged("pause_gaps")
        for bx, sx in itertools.permutations(books, 2):
            usd, net = gap(books[bx], books[sx], size, self.fees[bx], self.fees[sx], wd)
            pct = books[sx]["bid"] / books[bx]["ask"] - 1
            st = n.setdefault("gap_stats", {}).setdefault(f"{bx}>{sx}", {})
            z = brain.stat_z(st, pct)
            brain.stat_add(st, pct)
            if net > 0:
                sig = not paused and net >= s["gap_min_usd"] and z >= s["gap_min_z"]
                self.pending.append({"t": time.time(), "pair": f"{bx}>{sx}", "net": net, "z": z, "signal": sig})
                if sig:
                    self.alert(f"gap_{bx}_{sx}", f"PEARL gap: buy {bx} {books[bx]['ask']:.4f}, sell {sx} {books[sx]['bid']:.4f}"
                                                 f" = ${net:.2f} on ${usd:.0f} after fees (paper)")
                if self.trader and self.trader.on and net > 0:  # live sizes differ from paper, so live re-checks its own edge
                    try:
                        did = self.trader.maybe_trade(bx, sx, books, self.fees[bx], self.fees[sx],
                                                      float(self.cfg.get("live", {}).get("min_profit_usd", 0.5)))
                    except Exception as e:  # a live error must never stop the paper scan; Trader already HALTs real trouble
                        did = f"error: {e}"
                    self.live_log = ([time.strftime("%H:%M:%S"), f"{bx}>{sx}", did], *self.live_log)[:20]
            if best is None or pct > best[1]:
                best = (f"{bx}>{sx}", pct, net)
        n["best_gap"] = best

    # --- mine vs buy (hourly) -----------------------------------------
    def poll_econ(self) -> dict:
        w = brain.http_json("https://whattomine.com/coins/469.json")
        nethash = float(w["nethash"])
        brain.remember("nethash", nethash)
        price = max((b["bid"] for b in self.books.values()), default=None)
        if price is None:
            price = float(brain.http_json("https://pool.kryptex.com/api/v1/coin/prl/price/chart")[-1]["price"])
        fee = float(self.cfg.get("fees_pct", 4.0)) / 100  # pool fee + miner dev fee
        cpt = coins_per_th_day(nethash, float(w["block_time"]), float(w["block_reward"]), fee)
        n = self.notes()
        n["usd_per_th_day"] = cpt * price
        th, watts, kwh = n.get("th"), n.get("watts"), float(self.cfg.get("power_usd_kwh", 0.15))
        recent = [p for p in brain.series("nethash") if p[0] > time.time() - 14 * 86400]
        tr = brain.trend_per_day(recent)
        e = {"price": price, "coins_per_th_day": cpt, "nethash_trend_day": tr, "learned_th": th, "learned_watts": watts}
        if th and watts:
            coins, power = th * cpt, watts * 24 / 1000 * kwh
            e |= {"coins_day": coins, "revenue_day": coins * price, "power_day": power, "profit_day": coins * price - power,
                  "cost_per_coin": power / coins if coins else None, "best_ask": min((b["ask"] for b in self.books.values()), default=price)}
            e["verdict"] = "mine" if e["cost_per_coin"] and e["cost_per_coin"] < e["best_ask"] else "buy"
            if tr is not None:
                e["profit_day_in_7d"] = coins / (1 + tr) ** 7 * price - power
                if tr > 0 and e["profit_day"] > 0:
                    e["days_to_break_even"] = math.log(coins * price / power) / math.log(1 + tr) if power else None
        self.econ = e
        return e

    def mining_should_pause(self, paused_now: bool) -> bool:
        """Hysteresis: pause after 2 losing hours in a row; resume only once profit clears the bar by 10% of revenue."""
        p, bar = self.econ.get("profit_day"), float(self.cfg.get("min_profit_usd_day", 0.0))
        if p is None:
            return False
        self.low_hours = self.low_hours + 1 if p < bar else 0
        if paused_now:
            return p < bar + 0.1 * self.econ["revenue_day"]
        if self.low_hours >= 2:
            self.alert("unprofitable", f"Mining paused: it would make ${p:.2f}/day after power. Buying PEARL is cheaper.")
            return True
        return False

    # --- funding carry (hourly) ---------------------------------------
    def coins(self) -> list[str]:
        return self.cfg.get("carry_coins") or DEFAULT_CARRY

    def backfill(self) -> None:
        """First run: 30 days of hourly funding per coin, so evolve has memory on day one."""
        for c in self.coins():
            if len(brain.series(f"funding:{c}")) >= 100:
                continue
            start, rows = int((time.time() - 30 * 86400) * 1000), []
            for _ in range(3):
                page = brain.http_json(HL, {"type": "fundingHistory", "coin": c, "startTime": start})
                rows += page
                if len(page) < 500:
                    break
                start = page[-1]["time"] + 1
            for r in rows:
                brain.remember(f"funding:{c}", float(r["fundingRate"]), r["time"] / 1000)

    def poll_carry(self) -> None:
        meta, ctx = brain.http_json(HL, {"type": "metaAndAssetCtxs"})
        rates = {a["name"]: float(x["funding"]) for a, x in zip(meta["universe"], ctx) if not a.get("isDelisted")}
        n, s = self.notes(), brain.MEM["settings"]
        n["carry_top"] = sorted(((round(r * 8760, 3), k) for k, r in rates.items()), reverse=True)[:10]
        notional, paused = float(self.cfg.get("carry_trade_usd", 1000)), brain.flagged("pause_carry")
        book = n.setdefault("carry", {})
        for c in self.coins():
            if c not in rates:
                continue
            f = rates[c]
            brain.remember(f"funding:{c}", f)
            pos = book.setdefault(c, {"in": False, "fc": None})
            if pos["fc"] is None:  # first time: start the forecast from the backfilled history, not one reading
                for _, f0 in brain.series(f"funding:{c}")[:-1]:
                    pos["fc"] = brain.ewma(pos["fc"], f0 * 8760, s["carry_alpha"])
            pos["fc"] = brain.ewma(pos["fc"], f * 8760, s["carry_alpha"])
            was = pos["in"]
            pnl = carry_step(pos, f, -1e9 if paused else pos["fc"], s, notional)  # a caution flag forces exits only
            if pnl:
                self.ledger({"kind": "carry", "coin": c, "pnl": round(pnl, 4)})
            if pos["in"] != was:
                self.alert(f"carry_{c}", f"Carry {'OPEN' if pos['in'] else 'CLOSED'} {c}: forecast funding "
                                         f"{pos['fc']:.0%}/yr (paper, ${notional:.0f})")

    # --- self-evolving (nightly) --------------------------------------
    def evolve(self, ai_suggest: dict | None = None) -> list[str]:
        out, s = [], brain.MEM["settings"]
        extra = lambda: [{**s, **ai_suggest}] if ai_suggest else []  # AI ideas compete; they get no free pass
        grid = [{**s, "gap_min_usd": u, "gap_min_z": z} for u in (0.25, 0.5, 1, 2, 5, 10) for z in (0, 1, 2, 3)]
        new, why = brain.walk_forward(self.notes().get("gap_events", []), s, grid + extra(), gap_score)
        out.append(f"gaps: {why}")
        if new != s:
            brain.evolution(f"gaps {s['gap_min_usd']}/{s['gap_min_z']} -> {new['gap_min_usd']}/{new['gap_min_z']} ({why})")
            s = brain.MEM["settings"] = new
        events = sorted([t, c, f] for c in self.coins() for t, f in brain.series(f"funding:{c}"))
        grid = [{**s, "carry_enter": e, "carry_exit": x, "carry_alpha": a} for e in (0.12, 0.15, 0.2, 0.3, 0.5, 0.8)
                for x in (0.0, 0.03, 0.06, 0.1, 0.2) for a in (0.05, 0.15, 0.4) if x < e]
        new, why = brain.walk_forward(events, s, grid + extra(), carry_score, min_events=24 * 14)
        out.append(f"carry: {why}")
        if new != s:
            brain.evolution(f"carry enter/exit/alpha {s['carry_enter']}/{s['carry_exit']}/{s['carry_alpha']} -> "
                            f"{new['carry_enter']}/{new['carry_exit']}/{new['carry_alpha']} ({why})")
            brain.MEM["settings"] = new
        return out

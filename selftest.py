"""Checks the math, offline. Run: python selftest.py   (prints OK or the failing check)"""
import math
import time

import tempfile
from pathlib import Path

import arb
import brain
import live
import miner
import pearlbot

_tmp = Path(tempfile.mkdtemp())  # never touch the real memory/ of an install
brain.MEM_FILE, brain.EVO_LOG, arb.LEDGER = _tmp / "brain.json", _tmp / "evolution.log", _tmp / "ledger.jsonl"

# economics: 100 TH/s on a 94.75 EH/s network, 201 s blocks, 2105.5 PEARL reward, 1.9% fee ~= 0.937/day
# (WhatToMine's own figure for those inputs on 2026-12-10 was 0.936)
assert abs(arb.coins_per_th_day(94_753_591_254_279_552_238, 201.0, 2105.53, 0.019105) * 100 - 0.937) < 0.005

# gaps: fees and withdrawal cost come off; book depth caps the size
buy = {"ask": 1.00, "ask_qty": 1000, "bid": 0.99, "bid_qty": 1000}
sell = {"ask": 1.03, "ask_qty": 1000, "bid": 1.02, "bid_qty": 50}
usd, net = arb.gap(buy, sell, 200, 0.001, 0.002, 0.5)
assert usd == 51.0 and abs(net - (51 * 1.02 * 0.998 - 51 * 1.001 - 0.5)) < 1e-9
assert arb.gap({**buy, "ask_qty": 0}, sell, 200, 0, 0, 0) == (0.0, 0.0)
ev = [[0, "a>b", 2.0, 2.5, 1.5], [1, "a>b", 0.4, 3.0, -0.2], [2, "b>a", 5.0, 0.2, -3.0]]
assert arb.gap_score(ev, {"gap_min_usd": 1.0, "gap_min_z": 1.0}) == 1.5

# carry: positive funding earns, fees are charged on the way in and out
s = {"carry_enter": 0.2, "carry_exit": 0.05, "carry_alpha": 1.0}
hours = [[t, "BTC", 0.3 / 8760] for t in range(100)]
assert abs(arb.carry_score(hours, s, 1000) - (99 * 0.3 / 8760 * 1000 - 2 * 1000 * arb.CARRY_FEE)) < 1e-9
assert arb.carry_score([[t, "BTC", 0.1 / 8760] for t in range(50)], s, 1000) == 0  # never enters below 20%/yr

# memory math
assert brain.ewma(None, 5, 0.1) == 5 and brain.ewma(10, 20, 0.5) == 15
st = {}
for x in [1, 2, 3, 4, 5, 6, 7, 8, 9, 10]:
    brain.stat_add(st, x)
assert abs(st["mean"] - 5.5) < 1e-12 and abs(math.sqrt(st["m2"] / 9) - 3.0277) < 1e-3
assert brain.stat_z(st, 5.5) == 0 and brain.stat_z({}, 99) == 0.0
pts = [[t * 3600, 100 * 1.02 ** (t / 24)] for t in range(48)]  # +2%/day
assert abs(brain.trend_per_day(pts) - 0.02) < 1e-9 and brain.trend_per_day(pts[:3]) is None

# bandit: untried first, broken never, then the better arm wins most pulls
assert brain.ucb_pick({"a": {"n": 3, "mean": 1}, "b": {"n": 0, "mean": 0}}) == "b"
assert brain.ucb_pick({"a": {"n": 0, "mean": 0, "broken": True}}) is None
arms = {"good": {"n": 0, "mean": 0.0}, "bad": {"n": 0, "mean": 0.0}}
for _ in range(200):
    k = brain.ucb_pick(arms)
    brain.arm_update(arms[k], 3.0 if k == "good" else 2.0)
assert arms["good"]["n"] > 150

# walk-forward: a candidate that only wins the old data is rejected; one that wins both is adopted
score = lambda evs, c: sum(e * c["w"] for e in evs)
cur = {"w": 1}
assert brain.walk_forward([1] * 70 + [-1] * 30, cur, [{"w": 2}], score)[0] == cur
assert brain.walk_forward([1] * 100, cur, [{"w": 2}], score)[0] == {"w": 2}
assert brain.walk_forward([1] * 5, cur, [{"w": 2}], score)[0] == cur  # too little memory: no change

# AI advisor output is data: unknown flags dropped, hours capped at 48, settings clamped to bounds
brain.MEM = brain._blank()
adv = brain.parse_ai('sure! {"summary":"ok","flags":[{"type":"pause_mining","reason":"fork","hours":500},'
                     '{"type":"send_funds","value":"x"}],"suggest":{"gap_min_usd":999,"temp_cap_c":120}}')
assert adv["suggest"] == {"gap_min_usd": 25.0}
added = brain.add_flags(adv["flags"], "ai")
assert len(added) == 1 and added[0]["until"] - time.time() <= 48 * 3600 + 1 and brain.flagged("pause_mining")
assert brain.parse_ai("not json") == {"summary": "", "flags": [], "suggest": {}}

# miner API parsing and args
api = {"algorithms": [{"hashrate": {"gpu": {"gpu0": 1.6e14, "total": 2.5e14}}, "shares": {"accepted": 40, "rejected": 1}}]}
assert miner.parse_api(api) == {"th": 250.0, "accepted": 40, "rejected": 1}
assert miner.parse_api({})["th"] is None
args = miner.build_args({"pool_url": "p:1", "wallet": "W", "worker": "r"}, "--x --y")
assert args[-2:] == ["--x", "--y"] and "W.r" in args

# wizard safety: a seed phrase is refused
assert pearlbot.looks_like_seed("abandon " * 12) and not pearlbot.looks_like_seed("prl1qxyz")

# live trading: signing matches Kraken's published example; keys round-trip through Windows DPAPI
assert live.kraken_sign("/0/private/AddOrder", "nonce=1616492376594&ordertype=limit&pair=XBTUSD&price=37500&type=buy&volume=1.25",
                        "1616492376594", "kQH5HW/8p1uGOVjbgWA7FunAmGO8lsSUXNsu3eow76sz84Q18fWxnyRzBHCd3pd5nE9qa99HAZtuZuj6F1huXg==") \
    == "4/dpxb3iT4tp/ZCVEwSnEsLxx0bqyhLpdfOpc6fn7OR8+UClSV5n9E6aSS8MPtnRfp32bAb0nmbRn6H8ndwLUQ=="
assert live.unprotect(live.protect("k3y")) == "k3y"
assert live.floor_to(12.3456, 1) == 12.3 and live.floor_to(0.3, 1) == 0.3


class FakeEx(live.Exchange):
    amount_dp = 1

    def __init__(self, name, cash=1000.0, coins=1000.0, fill=1.0, boom=False):
        self.name, self.cash, self.coins, self.fill, self.boom, self.orders = name, cash, coins, fill, boom, []

    def balances(self):
        return {"USDT": self.cash, "PEARL": self.coins}

    def trade(self, side, coins, price):
        if self.boom:
            raise RuntimeError("exchange said no")
        self.orders.append((side, coins, price))
        return live.floor_to(coins * self.fill, 1)


books = {"a": {"ask": 1.00, "ask_qty": 1e6, "bid": 0.99, "bid_qty": 1e6}, "b": {"ask": 1.06, "ask_qty": 1e6, "bid": 1.05, "bid_qty": 1e6}}
LIVE = {"live": {"enabled": True, "accepted": live.ACCEPT, "trade_usd": 50, "max_usd_day": 120, "max_trades_day": 10}}
said = []
brain.MEM = brain._blank()
t = live.Trader(LIVE, lambda k, m, **kw: said.append(m), {"a": FakeEx("a"), "b": FakeEx("b")})
assert t.on and t.maybe_trade("a", "b", books, 0.001, 0.001, 0.5).startswith("traded")
assert t.ex["a"].orders == [("buy", 50.0, 1.0)] and t.ex["b"].orders == [("sell", 50.0, 1.05)]
assert abs(t.state()["pnl"] - (50 * 1.05 * 0.999 - 50 * 1.001)) < 1e-9
t.maybe_trade("a", "b", books, 0.001, 0.001, 0.5)              # $100 used of $120
assert t.maybe_trade("a", "b", books, 0.001, 0.001, 0.5).startswith("traded")  # only $20 left: sized down to fit
assert t.ex["a"].orders[-1] == ("buy", 20.0, 1.0) and t.state()["usd_today"] == 120
assert t.maybe_trade("a", "b", books, 0.001, 0.001, 0.5) == "daily cap reached"
assert live.Trader({"live": {**LIVE["live"], "accepted": "yes"}}, None, {"a": FakeEx("a"), "b": FakeEx("b")}).on is False
brain.MEM = brain._blank()
t = live.Trader(LIVE, lambda k, m, **kw: said.append(m), {"a": FakeEx("a", cash=10), "b": FakeEx("b")})
assert t.maybe_trade("a", "b", books, 0.001, 0.001, 0.5) == "not enough balance" and not t.ex["b"].orders
assert t.maybe_trade("a", "b", books, 0.001, 0.001, 9.0).startswith("edge too thin")
brain.MEM = brain._blank()
t = live.Trader(LIVE, lambda k, m, **kw: said.append(m), {"a": FakeEx("a"), "b": FakeEx("b", fill=0.5)})
assert t.maybe_trade("a", "b", books, 0.001, 0.001, 0.5) == "halted" and "uneven fill" in t.state()["halted"]
assert t.maybe_trade("a", "b", books, 0.001, 0.001, 0.5).startswith("halted:")   # stays halted until a human resumes
brain.MEM = brain._blank()
t = live.Trader(LIVE, lambda k, m, **kw: said.append(m), {"a": FakeEx("a"), "b": FakeEx("b", boom=True)})
assert t.maybe_trade("a", "b", books, 0.001, 0.001, 0.5) == "halted" and "order error" in t.state()["halted"]
brain.MEM = brain._blank()
brain.add_flags([{"type": "skip_exchange", "value": "b"}], "test")
t = live.Trader(LIVE, lambda k, m, **kw: None, {"a": FakeEx("a"), "b": FakeEx("b")})
assert t.maybe_trade("a", "b", books, 0.001, 0.001, 0.5) == "caution flag"

# defender: exclusion matching ignores case and a trailing backslash; no UAC (we stub the shell call)
import defender
defender._ps = lambda script, elevated=False: (0, "C:\\Other\nC:\\Users\\mike_\\Projects\\pearl-bot-template\\MINER\\")
assert defender.is_excluded(Path(r"C:\Users\mike_\Projects\pearl-bot-template\miner"))
defender._ps = lambda script, elevated=False: (0, "C:\\Somewhere\\else")
assert not defender.is_excluded(Path(r"C:\Users\mike_\Projects\pearl-bot-template\miner"))
# a single quote in a folder name must be escaped for PowerShell (no injection)
assert defender._q(r"C:\Users\O'Brien\miner") == r"C:\Users\O''Brien\miner"

print("OK: all checks passed")

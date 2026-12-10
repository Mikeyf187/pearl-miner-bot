"""Live trading: OFF unless you switch it on in setup and type I UNDERSTAND.

What it does: when the price-gap bot sees PEARL cheaper on one exchange than another (after fees), it buys on the cheap
one and sells on the dear one AT THE SAME TIME, using money you already keep on both: USDT/USD on each, plus PEARL on
each. It never withdraws or moves coins between exchanges (make your API keys trade-only, no withdraw rights).
You rebalance by hand now and then.

Guardrails: a $ cap per day, a trade-count cap per day, a minimum profit per trade, a balance check before every
trade, and a HALT on anything unexpected (an error, or one side filling while the other doesn't). After a halt, only
you can resume, from the dashboard. Keys are encrypted with Windows DPAPI: only your Windows account can read them.
Exchanges: MEXC, Gate, Kraken. Coinbase stays price-only (its keys need a crypto library this template doesn't ship).
"""
from __future__ import annotations

import base64
import ctypes
import hashlib
import hmac
import json
import math
import threading
import time
import urllib.parse
import urllib.request
from ctypes import wintypes

import brain

ACCEPT = "I UNDERSTAND"


# ---------------------------------------------------------------- key storage (Windows DPAPI)
class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes, protect: bool) -> bytes:
    crypt = ctypes.windll.crypt32
    buf = ctypes.create_string_buffer(data, len(data))  # keep a reference: the call reads it
    src = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = _Blob()
    fn = crypt.CryptProtectData if protect else crypt.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError("Windows could not decrypt the saved API key (was config.json copied from another PC?). Run setup.bat.")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def protect(text: str) -> str:
    return base64.b64encode(_dpapi(text.encode(), True)).decode()


def unprotect(blob: str) -> str:
    return _dpapi(base64.b64decode(blob), False).decode()


# ---------------------------------------------------------------- signing (pure, known-answer tested)
def kraken_sign(path: str, postdata: str, nonce: str, secret_b64: str) -> str:
    msg = path.encode() + hashlib.sha256((nonce + postdata).encode()).digest()
    return base64.b64encode(hmac.new(base64.b64decode(secret_b64), msg, hashlib.sha512).digest()).decode()


def mexc_sign(query: str, secret: str) -> str:
    return hmac.new(secret.encode(), query.encode(), hashlib.sha256).hexdigest()


def gate_sign(method: str, path: str, query: str, body: str, ts: str, secret: str) -> str:
    payload = "\n".join([method, path, query, hashlib.sha512(body.encode()).hexdigest(), ts])
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha512).hexdigest()


def floor_to(x: float, decimals: int) -> float:
    f = 10 ** decimals
    return math.floor(x * f + 1e-9) / f


def _req(url: str, method: str = "GET", headers: dict | None = None, data: bytes | None = None):
    req = urllib.request.Request(url, data=data, method=method, headers={"User-Agent": "pearl-bot-template/1.0", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:  # exchanges put the real reason in the body
        raise RuntimeError(f"{e.code} {e.read().decode(errors='replace')[:300]}") from None


# ---------------------------------------------------------------- exchanges
class Exchange:
    """quote = the cash asset, amount_dp / price_dp = decimals the exchange accepts."""
    name, quote, amount_dp, price_dp, min_coins, min_usd = "", "USDT", 2, 4, 3.0, 5.0

    def __init__(self, key: str, secret: str):
        self.key, self.secret = key, secret

    def balances(self) -> dict: ...
    def place(self, side: str, coins: float, price: float, test: bool = False) -> str: ...
    def filled(self, oid: str) -> tuple[float, bool]: ...   # (coins filled, finished?)
    def cancel(self, oid: str) -> None: ...

    def trade(self, side: str, coins: float, price: float) -> float:
        """Place a fill-or-cancel style order and return the coins actually filled."""
        oid = self.place(side, coins, price)
        for _ in range(6):
            time.sleep(0.5)
            got, done = self.filled(oid)
            if done:
                return got
        self.cancel(oid)
        time.sleep(0.5)
        return self.filled(oid)[0]


class Mexc(Exchange):
    name, quote, amount_dp, price_dp = "mexc", "USDT", 2, 3
    BASE = "https://api.mexc.com"

    def _call(self, method: str, path: str, params: dict):
        q = urllib.parse.urlencode({**params, "recvWindow": 5000, "timestamp": int(time.time() * 1000)})
        q += "&signature=" + mexc_sign(q, self.secret)
        return _req(f"{self.BASE}{path}?{q}", method, {"X-MEXC-APIKEY": self.key, "Content-Type": "application/json"})

    def balances(self):
        return {b["asset"]: float(b["free"]) for b in self._call("GET", "/api/v3/account", {})["balances"]}

    def place(self, side, coins, price, test=False):
        # MEXC has no IOC for PEARL: a plain LIMIT, then trade() cancels whatever didn't fill
        d = self._call("POST", "/api/v3/order/test" if test else "/api/v3/order",
                       {"symbol": "PEARLUSDT", "side": side.upper(), "type": "LIMIT", "quantity": f"{coins:.{self.amount_dp}f}",
                        "price": f"{price:.{self.price_dp}f}"})
        return str(d.get("orderId", "test"))

    def filled(self, oid):
        d = self._call("GET", "/api/v3/order", {"symbol": "PEARLUSDT", "orderId": oid})
        return float(d["executedQty"]), d["status"] in ("FILLED", "CANCELED", "PARTIALLY_CANCELED")

    def cancel(self, oid):
        try:
            self._call("DELETE", "/api/v3/order", {"symbol": "PEARLUSDT", "orderId": oid})
        except RuntimeError:
            pass  # already filled or gone; filled() tells the truth


class Gate(Exchange):
    name, quote, amount_dp, price_dp = "gate", "USDT", 1, 4
    BASE, PREFIX = "https://api.gateio.ws", "/api/v4"

    def _call(self, method: str, path: str, query: str = "", body: dict | None = None):
        b = json.dumps(body) if body else ""
        ts = str(int(time.time()))
        h = {"KEY": self.key, "Timestamp": ts, "SIGN": gate_sign(method, self.PREFIX + path, query, b, ts, self.secret),
             "Content-Type": "application/json", "Accept": "application/json"}
        return _req(f"{self.BASE}{self.PREFIX}{path}" + (f"?{query}" if query else ""), method, h, b.encode() if b else None)

    def balances(self):
        return {a["currency"]: float(a["available"]) for a in self._call("GET", "/spot/accounts")}

    def place(self, side, coins, price, test=False):
        if test:
            return "test"  # Gate has no validate-only order; setup checks keys with balances()
        d = self._call("POST", "/spot/orders", body={"currency_pair": "PEARL_USDT", "side": side, "type": "limit", "account": "spot",
                                                     "amount": f"{coins:.{self.amount_dp}f}", "price": f"{price:.{self.price_dp}f}",
                                                     "time_in_force": "ioc"})
        return str(d["id"])

    def filled(self, oid):
        d = self._call("GET", f"/spot/orders/{oid}", "currency_pair=PEARL_USDT")
        return float(d["amount"]) - float(d["left"]), d["status"] in ("closed", "cancelled")

    def cancel(self, oid):
        try:
            self._call("DELETE", f"/spot/orders/{oid}", "currency_pair=PEARL_USDT")
        except RuntimeError:
            pass


class Kraken(Exchange):
    name, quote, amount_dp, price_dp = "kraken", "ZUSD", 5, 4
    BASE = "https://api.kraken.com"

    def _call(self, method: str, params: dict):
        nonce = str(int(time.time() * 1000))
        post = urllib.parse.urlencode({"nonce": nonce, **params})
        path = f"/0/private/{method}"
        d = _req(self.BASE + path, "POST", {"API-Key": self.key, "API-Sign": kraken_sign(path, post, nonce, self.secret),
                                            "Content-Type": "application/x-www-form-urlencoded"}, post.encode())
        if d.get("error"):
            raise RuntimeError(f"kraken {d['error']}")
        return d["result"]

    def balances(self):
        return {k: float(v) for k, v in self._call("Balance", {}).items()}

    def place(self, side, coins, price, test=False):
        p = {"pair": "PEARLUSD", "type": side, "ordertype": "limit", "volume": f"{coins:.{self.amount_dp}f}",
             "price": f"{price:.{self.price_dp}f}", "timeinforce": "IOC"}
        d = self._call("AddOrder", {**p, "validate": "true"} if test else p)
        return "test" if test else d["txid"][0]

    def filled(self, oid):
        o = self._call("QueryOrders", {"txid": oid})[oid]
        return float(o["vol_exec"]), o["status"] in ("closed", "canceled", "expired")

    def cancel(self, oid):
        try:
            self._call("CancelOrder", {"txid": oid})
        except RuntimeError:
            pass


LIVE_EXCHANGES = {"mexc": Mexc, "gate": Gate, "kraken": Kraken}


def check_keys(ex: Exchange, price: float) -> str:
    """Setup's 'check my keys': read balances, then a validate-only order where the exchange offers one."""
    bal = ex.balances()
    ex.place("buy", max(ex.min_coins, 5.0), round(price * 0.5, ex.price_dp), test=True)
    return f"{ex.name}: keys OK. {bal.get(ex.quote, 0):.2f} {ex.quote}, {bal.get('PEARL', 0):.2f} PEARL available."


# ---------------------------------------------------------------- the trader
class Trader:
    def __init__(self, cfg: dict, alert, exchanges: dict[str, Exchange] | None = None):
        self.cfg, self.alert = cfg.get("live", {}), alert
        self.fees = cfg.get("fees", {})
        self.lock = threading.Lock()
        if exchanges is None:
            exchanges = {}
            for name, k in self.cfg.get("keys", {}).items():
                if name in LIVE_EXCHANGES:
                    exchanges[name] = LIVE_EXCHANGES[name](unprotect(k["key"]), unprotect(k["secret"]))
        self.ex = exchanges

    @property
    def on(self) -> bool:
        return bool(self.cfg.get("enabled") and self.cfg.get("accepted") == ACCEPT and len(self.ex) >= 2)

    def state(self) -> dict:
        st = brain.MEM["notes"].setdefault("live", {"pnl": 0.0, "halted": "", "trades": []})
        today = time.strftime("%Y-%m-%d")
        if st.get("day") != today:
            st.update(day=today, usd_today=0.0, trades_today=0)
        return st

    def halt(self, why: str) -> None:
        self.state()["halted"] = why
        brain.save()
        self.alert("live_halt", "LIVE TRADING HALTED: " + why + " Check both exchanges, then press Resume live.")

    def maybe_trade(self, bx: str, sx: str, books: dict, fee_b: float, fee_s: float, min_net: float) -> str:
        """Returns what it did (for the log). Every 'no' is cheap; every 'yes' is checked twice."""
        if not self.on or bx not in self.ex or sx not in self.ex:
            return "live off for this pair"
        if not self.lock.acquire(blocking=False):
            return "a live trade is already running"
        try:
            st = self.state()
            if st["halted"]:
                return "halted: " + st["halted"]
            if brain.flagged("pause_gaps") or brain.flagged("skip_exchange", bx) or brain.flagged("skip_exchange", sx):
                return "caution flag"
            cap = float(self.cfg.get("max_usd_day", 100)) - st["usd_today"]
            if st["trades_today"] >= int(self.cfg.get("max_trades_day", 10)) or cap <= 0:
                return "daily cap reached"
            B, S = self.ex[bx], self.ex[sx]
            ask, bid = books[bx]["ask"], books[sx]["bid"]
            dp = min(B.amount_dp, S.amount_dp)
            usd = min(float(self.cfg.get("trade_usd", 50)), cap, books[bx]["ask_qty"] * ask, books[sx]["bid_qty"] * bid)
            coins = floor_to(usd / ask, dp)
            if coins < max(B.min_coins, S.min_coins) or coins * ask < max(B.min_usd, S.min_usd):
                return "too small for the exchanges' minimums"
            net = coins * bid * (1 - fee_s) - coins * ask * (1 + fee_b)
            if net < min_net:
                return f"edge too thin (${net:.2f})"
            have_cash, have_coin = B.balances().get(B.quote, 0.0), S.balances().get("PEARL", 0.0)
            if have_cash < coins * ask * (1 + fee_b) * 1.01 or have_coin < coins:
                self.alert("live_funds", f"Live gap {bx}->{sx} skipped: need {coins * ask:.2f} {B.quote} on {bx} and "
                                         f"{coins} PEARL on {sx} (have {have_cash:.2f} / {have_coin:.2f}). Rebalance by hand.")
                return "not enough balance"
            res: dict = {}

            def leg(k, ex, side, price):
                try:
                    res[k] = ex.trade(side, coins, price)
                except Exception as e:
                    res[k] = e
            legs = [threading.Thread(target=leg, args=("buy", B, "buy", ask)), threading.Thread(target=leg, args=("sell", S, "sell", bid))]
            for t in legs:
                t.start()
            for t in legs:
                t.join(30)
            got_b, got_s = res.get("buy"), res.get("sell")
            if isinstance(got_b, Exception) or isinstance(got_s, Exception) or got_b is None or got_s is None:
                self.halt(f"order error on {bx}->{sx}: buy={got_b!r} sell={got_s!r}.")
                return "halted"
            spent = got_b * ask
            st["usd_today"] += spent
            if abs(got_b - got_s) > 10 ** -dp / 2:
                self.halt(f"uneven fill on {bx}->{sx}: bought {got_b}, sold {got_s} PEARL.")
                return "halted"
            if got_b == 0:
                return "neither side filled (gap closed)"
            pnl = got_s * bid * (1 - fee_s) - spent * (1 + fee_b)
            st["trades_today"] += 1
            st["pnl"] += pnl
            st["trades"] = (st["trades"] + [[time.strftime("%m-%d %H:%M"), f"{bx}>{sx}", got_b, round(pnl, 4)]])[-50:]
            brain.save()
            self.alert(f"live_{bx}_{sx}", f"LIVE trade: bought {got_b} PEARL on {bx} @ {ask}, sold on {sx} @ {bid}: ${pnl:+.2f}", cooldown=0)
            return f"traded ${pnl:+.2f}"
        finally:
            self.lock.release()

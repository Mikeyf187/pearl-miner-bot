"""Pearl Bot: one app, two bots (miner + paper arbitrage), one hybrid brain, one dashboard.

    python pearlbot.py setup      first-run wizard (start.bat runs it for you)
    python pearlbot.py run        start the bots + dashboard (start.bat does this in the background)
    python pearlbot.py stop       stop everything (stop.bat)
"""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import sys
import threading
import time
import urllib.request
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

if sys.version_info < (3, 10):
    sys.exit("Pearl Bot needs Python 3.10 or newer: https://www.python.org/downloads/")

import arb
import brain
import live
import defender
import miner

HERE = Path(__file__).resolve().parent
CFG_FILE = HERE / "config.json"
BOT_PID = HERE / "memory" / "bot.pid"
(HERE / "logs").mkdir(exist_ok=True)
brain.MEM_DIR.mkdir(exist_ok=True)
log = logging.getLogger("pearlbot")
log.setLevel(logging.INFO)
log.addHandler(logging.handlers.RotatingFileHandler(HERE / "logs" / "bot.log", maxBytes=1_000_000, backupCount=3, encoding="utf8"))
log.handlers[0].setFormatter(logging.Formatter("%(asctime)s %(message)s"))

CFG: dict = {}
EVENTS: deque = deque(maxlen=60)
_last_alert: dict = {}


# ---------------------------------------------------------------- alerts
def post(url: str, body: dict) -> None:
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "pearl-bot-template/1.0"})
    urllib.request.urlopen(req, timeout=15).close()


def send(msg: str) -> None:
    text = f"[Pearl Bot {CFG.get('worker', '')}] {msg}"
    for name, fn in (("Discord", lambda: post(CFG["discord_webhook"], {"content": text[:1900]}) if CFG.get("discord_webhook") else None),
                     ("Telegram", lambda: post(f"https://api.telegram.org/bot{CFG['telegram_token']}/sendMessage",
                                               {"chat_id": CFG["telegram_chat"], "text": text[:4000]})
                      if CFG.get("telegram_token") and CFG.get("telegram_chat") else None)):
        try:
            fn()
        except Exception as e:
            log.info("%s alert failed: %s", name, e)


def alert(key: str, msg: str, cooldown: float = 1800) -> None:
    """Log + dashboard always; phone at most once per key per 30 min."""
    log.info("ALERT %s", msg)
    EVENTS.appendleft([time.strftime("%H:%M"), msg])
    if time.time() - _last_alert.get(key, 0) >= cooldown:
        _last_alert[key] = time.time()
        threading.Thread(target=send, args=(msg,), daemon=True).start()


# ---------------------------------------------------------------- setup wizard
def ask(q: str, default: str = "") -> str:
    a = input(f"{q}{f' [{default}]' if default else ''}: ").strip()
    return a or default


def yes(q: str, default: bool = True) -> bool:
    return ask(q + (" (Y/n)" if default else " (y/N)"), "y" if default else "n").lower().startswith("y")


def looks_like_seed(s: str) -> bool:
    return len(s.split()) >= 12


def setup_defender(c: dict) -> None:
    """Offer a Windows Defender folder exclusion so SRBMiner isn't quarantined. UAC prompt = the user's consent."""
    c["defender_exclude"] = False
    if not defender.available():
        print("(Microsoft Defender isn't your active antivirus. If your antivirus quarantines the miner, add a folder\n"
              f" exclusion for {miner.MINER_DIR} by hand, or allow it when prompted.)")
        return
    print("\nMining programs are flagged by almost every antivirus - it's a false positive from how miners use the GPU.\n"
          "Windows will likely quarantine SRBMiner. I can add a Defender EXCLUSION for just the miner folder\n"
          f"  {miner.MINER_DIR}\n"
          "so Defender leaves that one folder alone. This does NOT turn Defender off and changes nothing else. Windows\n"
          "will show an admin (UAC) prompt - you have to click Yes. Only do this because YOU chose to run a miner; an\n"
          "exclusion means anything in that folder is unscanned, and the bot only puts SHA-256-verified official\n"
          "SRBMiner releases there.")
    if yes("Add the Defender folder exclusion now (shows a UAC prompt)?", True):
        ok, msg = defender.add_exclusion(miner.MINER_DIR)
        print("  " + msg)
        c["defender_exclude"] = ok
    else:
        print("  Skipped. If the miner gets quarantined, re-run setup.bat and say yes, or allow it in Windows Security.")


def setup_live(lv: dict, exchanges: list[str]) -> dict:
    lv = dict(lv)
    print("\nLIVE TRADING (optional, real money). The gap bot can trade for real on MEXC, Gate and Kraken using money you\n"
          "already keep on BOTH exchanges of a pair (USDT/USD and PEARL). It never withdraws. Make API keys with TRADE\n"
          "rights only - NO withdraw rights - and limit them to your IP if the exchange offers it. Real trades can lose\n"
          "money (a gap can close mid-trade). Caps and an automatic halt limit the damage; they don't remove it.")
    if not yes("Turn on live trading?", bool(lv.get("enabled"))):
        lv["enabled"] = False
        return lv
    if ask(f"Type {live.ACCEPT} to continue") != live.ACCEPT:
        print("  Live trading stays OFF.")
        lv["enabled"] = False
        return lv
    lv.update(enabled=True, accepted=live.ACCEPT)
    lv["trade_usd"] = float(ask("  Max $ per live trade", str(lv.get("trade_usd", 50))))
    lv["max_usd_day"] = float(ask("  Max $ traded per day (all trades)", str(lv.get("max_usd_day", 100))))
    lv["max_trades_day"] = int(ask("  Max live trades per day", str(lv.get("max_trades_day", 10))))
    lv["min_profit_usd"] = float(ask("  Min profit per trade after fees, $", str(lv.get("min_profit_usd", 0.5))))
    keys = lv.setdefault("keys", {})
    for name in [e for e in exchanges if e in live.LIVE_EXCHANGES]:
        k = ask(f"  {name} API key (Enter = {'keep saved' if name in keys else 'skip'})")
        if k:
            keys[name] = {"key": live.protect(k), "secret": live.protect(ask(f"  {name} API secret"))}
        if name in keys and yes(f"  Check the {name} keys now (reads balance, sends a test-only order)?"):
            try:
                ex = live.LIVE_EXCHANGES[name](live.unprotect(keys[name]["key"]), live.unprotect(keys[name]["secret"]))
                price = arb.EXCHANGES[name][0]()[0]
                print("   ", live.check_keys(ex, price))
            except Exception as e:
                print(f"    {name} check FAILED: {e}")
    if len(keys) < 2:
        print("  Live trading needs keys on at least 2 exchanges; it stays off until then.")
    return lv


def setup() -> None:
    old = json.loads(CFG_FILE.read_text(encoding="utf8")) if CFG_FILE.exists() else {}
    print("\n=== Pearl Bot setup ===  (Enter keeps the value in [brackets])\n"
          "Only PUBLIC things go here: a receiving address, never a seed phrase or password.\n")
    c = dict(old)
    c["mining"] = yes("Mine Pearl with your NVIDIA GPU(s)?", old.get("mining", True))
    if c["mining"]:
        names = list(miner.POOLS)
        print("\nPools:")
        for i, k in enumerate(names, 1):
            print(f"  {i}. {k:11} wallet = {miner.POOLS[k][1]}")
        print(f"  {len(names) + 1}. custom      (paste any PearlHash stratum address)")
        pick = ask("Pick a pool", str(names.index(old["pool"]) + 1 if old.get("pool") in names else 1))
        if pick.isdigit() and 1 <= int(pick) <= len(names):
            c["pool"] = names[int(pick) - 1]
            c["pool_url"] = miner.POOLS[c["pool"]][0]
        else:
            c["pool"], c["pool_url"] = "custom", ask("Pool address (host:port)", old.get("pool_url", ""))
        while True:
            w = ask(f"Wallet ({miner.POOLS.get(c['pool'], ('', 'your address'))[1]})", old.get("wallet", ""))
            if looks_like_seed(w):
                print("  !! That looks like a SEED PHRASE. Never type it anywhere. Use your receiving address.")
            elif w:
                c["wallet"] = w.replace(" ", "")
                break
        c["worker"] = ask("Name for this PC (shows on the pool)", old.get("worker", "rig1"))
        c["temp_cap_c"] = float(ask("Pause mining if a GPU reaches (C)", str(old.get("temp_cap_c", 83))))
        apps = ask("Pause while these apps run (comma list of .exe, e.g. cod.exe,blender.exe)", ",".join(old.get("pause_for", [])))
        c["pause_for"] = [a.strip() for a in apps.split(",") if a.strip()]
        print("\nThe bot downloads SRBMiner-MULTI (closed source, 2% dev fee) from its official GitHub and checks its\n"
              "SHA-256 against GitHub's published hash before it runs.")
        c["miner_consent"] = yes("OK to download it?", old.get("miner_consent", True))
        if c["miner_consent"]:
            setup_defender(c)
    c["power_usd_kwh"] = float(ask("Your electricity price, $ per kWh", str(old.get("power_usd_kwh", 0.15))))
    c["arbitrage"] = yes("\nRun the PAPER arbitrage bot (price gaps + funding carry, no keys, no real trades)?", old.get("arbitrage", True))
    if c["arbitrage"]:
        ex = ask(f"Exchanges to watch ({','.join(arb.EXCHANGES)})", ",".join(old.get("exchanges", arb.EXCHANGES)))
        c["exchanges"] = [e.strip().lower() for e in ex.split(",") if e.strip().lower() in arb.EXCHANGES]
        c["arb_trade_usd"] = float(ask("Paper size per gap trade, $", str(old.get("arb_trade_usd", 200))))
        c["carry_trade_usd"] = float(ask("Paper size per carry position, $", str(old.get("carry_trade_usd", 1000))))
        c["live"] = setup_live(old.get("live", {}), c["exchanges"])
    print("\nAlerts (leave blank to skip). Discord: Server Settings > Integrations > Webhooks > Copy URL.")
    c["discord_webhook"] = ask("Discord webhook URL", old.get("discord_webhook", ""))
    print("Telegram: message @BotFather for a token, then message your bot and open\n"
          "https://api.telegram.org/bot<TOKEN>/getUpdates to find your chat id.")
    c["telegram_token"] = ask("Telegram bot token", old.get("telegram_token", ""))
    c["telegram_chat"] = ask("Telegram chat id", old.get("telegram_chat", "")) if c["telegram_token"] else ""
    ai = dict(old.get("ai", {}))
    print("\nOptional AI advisor (hybrid brain). Math always decides; the AI reads release notes, can only make the bot\n"
          "MORE careful for up to 48 h, and its setting ideas must pass the same test as the math's own.")
    ai["enabled"] = yes("Turn on the AI advisor?", ai.get("enabled", False))
    if ai["enabled"]:
        print("  Any OpenAI-style endpoint works. Examples:\n   Ollama (free, local): http://localhost:11434/v1  model e.g. qwen3:8b  key: blank\n"
              "   OpenRouter: https://openrouter.ai/api/v1   OpenAI: https://api.openai.com/v1")
        ai["base_url"] = ask("  Base URL", ai.get("base_url", "http://localhost:11434/v1"))
        ai["model"] = ask("  Model", ai.get("model", ""))
        ai["api_key"] = ask("  API key (blank for local)", ai.get("api_key", ""))
    c["ai"] = ai
    c.setdefault("port", 8765)
    CFG_FILE.write_text(json.dumps(c, indent=2), encoding="utf8")
    print(f"\nSaved {CFG_FILE.name}.")
    startup = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup/pearl-bot.bat"
    if yes("Start Pearl Bot automatically when you log in to Windows?", startup.exists()):
        startup.write_text(f'@echo off\ncd /d "{HERE}"\ncall start.bat --quiet\n', encoding="utf8")
    elif startup.exists():
        startup.unlink()
    if (c.get("discord_webhook") or c.get("telegram_token")) and yes("Send a test alert now?"):
        CFG.update(c)
        send("Test alert: Pearl Bot can reach you.")
    print("Done. start.bat runs the bot and opens the dashboard.\n")


# ---------------------------------------------------------------- the bots
class Bot:
    def __init__(self):
        self.trader = None
        if CFG.get("live", {}).get("enabled"):
            try:
                self.trader = live.Trader(CFG, alert)
            except Exception as e:
                alert("live_keys", f"Live trading is OFF: {e}")
        self.arb = arb.Arb(CFG, alert, self.trader)
        self.sup = miner.Supervisor(CFG, alert, lambda: brain.MEM["notes"].get("usd_per_th_day")) if CFG.get("mining") else None
        self.ai_summary = brain.MEM["notes"].get("ai_summary", "")
        self.evolving = False

    def loop(self, every: float, fn, name: str) -> None:
        def run():
            while True:
                try:
                    fn()
                except Exception as e:
                    log.info("%s error: %s", name, e)
                time.sleep(every)
        threading.Thread(target=run, daemon=True, name=name).start()

    def hourly(self) -> None:
        if CFG.get("arbitrage") and not brain.MEM["notes"].get("backfilled"):
            self.arb.backfill()
            brain.MEM["notes"]["backfilled"] = True
        self.arb.poll_econ()
        if self.sup:
            self.sup.profit_pause = self.arb.mining_should_pause(self.sup.profit_pause)
        if CFG.get("arbitrage"):
            self.arb.poll_carry()
        brain.save()

    def nightly(self) -> None:
        n = brain.MEM["notes"]
        if time.localtime().tm_hour == CFG.get("evolve_hour", 3) and n.get("evolved") != time.strftime("%Y-%m-%d"):
            n["evolved"] = time.strftime("%Y-%m-%d")
            self.evolve()

    def evolve(self) -> list[str]:
        if self.evolving:
            return ["already running"]
        self.evolving = True
        try:
            sug = None
            try:
                adv = brain.ai_advise(CFG.get("ai", {}), self.ai_context())
            except Exception as e:
                adv = None
                log.info("AI advisor failed (math carries on): %s", e)
            if adv:
                for f in brain.add_flags(adv["flags"], "ai"):
                    alert(f"flag_{f['type']}", f"AI caution flag: {f['type']} {f['value']} - {f['reason']}")
                sug = adv["suggest"] or None
                self.ai_summary = brain.MEM["notes"]["ai_summary"] = adv["summary"]
                if adv["summary"]:
                    alert("ai_summary", "Daily summary: " + adv["summary"], cooldown=3600)
            out = self.arb.evolve(sug) if CFG.get("arbitrage") else []
            for line in out:
                log.info("evolve %s", line)
            brain.MEM["notes"]["last_evolve"] = [time.strftime("%Y-%m-%d %H:%M"), out]
            brain.save()
            return out
        finally:
            self.evolving = False

    def ai_context(self) -> dict:
        ctx = {"settings": brain.MEM["settings"], "economics": self.arb.econ, "flags": brain.active_flags(),
               "bandit": brain.MEM["bandit"], "notes": {k: v for k, v in brain.MEM["notes"].items()
                                                        if k in ("th", "watts", "reject_pct", "paper_gaps", "paper_carry", "best_gap", "carry_top")}}
        for name, repo in (("miner_release", miner.REPO), ("pearl_release", "pearl-research-labs/pearl")):
            try:
                d = brain.http_json(f"https://api.github.com/repos/{repo}/releases/latest")
                ctx[name] = {"tag": d.get("tag_name"), "date": d.get("published_at"), "notes": (d.get("body") or "")[:1500]}
            except Exception:
                pass
        return ctx

    def start(self) -> None:
        if self.sup:
            self.loop(15, self.sup.tick, "miner")
        if CFG.get("arbitrage"):
            self.loop(10 if self.trader and self.trader.on else 60, self.arb.poll_gaps, "gaps")  # live needs fresher prices
            time.sleep(5)  # first prices in before the hourly job uses them
        self.loop(3600, self.hourly, "hourly")
        self.loop(300, lambda: (self.nightly(), brain.save()), "save")

    def state(self) -> dict:
        n = brain.MEM["notes"]
        tail = brain.EVO_LOG.read_text(encoding="utf8").splitlines()[-15:] if brain.EVO_LOG.exists() else []
        return {
            "worker": CFG.get("worker"), "pool": CFG.get("pool"), "mining_on": bool(self.sup), "arb_on": bool(CFG.get("arbitrage")),
            "status": self.sup.status if self.sup else "mining off in setup", "arm": self.sup.arm if self.sup else None,
            "gpus": miner.gpus(), "econ": self.arb.econ, "books": self.arb.books, "settings": brain.MEM["settings"],
            "bandit": brain.MEM["bandit"], "flags": brain.active_flags(), "events": list(EVENTS), "evolution": tail,
            "learned": {k: n.get(k) for k in ("th", "watts", "reject_pct", "usd_per_th_day")},
            "paper": {"gaps": n.get("paper_gaps", 0.0), "carry": n.get("paper_carry", 0.0)}, "best_gap": n.get("best_gap"),
            "carry": n.get("carry", {}), "carry_top": n.get("carry_top", []), "ai_on": bool(CFG.get("ai", {}).get("enabled")),
            "ai_summary": self.ai_summary, "last_evolve": n.get("last_evolve"), "gap_events": len(n.get("gap_events", [])),
            "price": brain.series("price")[-240:], "power_usd_kwh": CFG.get("power_usd_kwh"),
            "live": self.live_state(),
        }

    def live_state(self) -> dict:
        if not self.trader:
            return {"on": False}
        st, c = self.trader.state(), self.trader.cfg
        return {"on": self.trader.on, "exchanges": list(self.trader.ex), "halted": st["halted"], "usd_today": st["usd_today"],
                "cap": c.get("max_usd_day", 100), "trades_today": st["trades_today"], "max_trades": c.get("max_trades_day", 10),
                "pnl": st["pnl"], "trades": st["trades"][-10:], "log": self.arb.live_log}

    def quit(self) -> None:
        if self.sup:
            self.sup.stop()
        brain.save()
        BOT_PID.unlink(missing_ok=True)
        log.info("stopped")
        os._exit(0)


def handler(bot: Bot):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                self.reply(200, (HERE / "dashboard.html").read_bytes(), "text/html; charset=utf-8")
            elif self.path == "/api/state":
                self.reply(200, json.dumps(bot.state(), default=str).encode())
            else:
                self.reply(404, b"{}")

        def do_POST(self):
            if self.headers.get("X-Pearl") != "1":  # custom header: other websites can't send it without our OK
                return self.reply(403, b"{}")
            act = self.path.rsplit("/", 1)[-1]
            if act == "pause" and bot.sup:
                bot.sup.hold = "paused by you"
            elif act == "resume" and bot.sup:
                bot.sup.hold = ""
                bot.sup.crashes.clear()
            elif act == "live_stop" and bot.trader:
                bot.trader.halt("stopped by you.")
            elif act == "live_resume" and bot.trader:
                bot.trader.state()["halted"] = ""
                brain.save()
            elif act == "evolve":
                threading.Thread(target=bot.evolve, daemon=True).start()
            elif act == "quit":
                self.reply(200, b'{"ok":true}')
                threading.Thread(target=bot.quit).start()
                return
            self.reply(200, b'{"ok":true}')
    return H


def url() -> str:
    return f"http://127.0.0.1:{CFG.get('port', 8765)}"


def running() -> bool:
    try:
        urllib.request.urlopen(url() + "/api/state", timeout=3).close()
        return True
    except Exception:
        return False


def run(quiet: bool = False) -> None:
    if running():  # already on: just show it
        webbrowser.open(url())
        return
    brain.load()
    bot = Bot()
    srv = ThreadingHTTPServer(("127.0.0.1", CFG.get("port", 8765)), handler(bot))
    BOT_PID.write_text(str(os.getpid()))
    log.info("started: mining=%s arbitrage=%s ai=%s", CFG.get("mining"), CFG.get("arbitrage"), CFG.get("ai", {}).get("enabled"))
    bot.start()
    alert("start", "Pearl Bot started.", cooldown=6 * 3600)
    if not quiet:
        webbrowser.open(url())
    srv.serve_forever()


def stop() -> None:
    try:
        req = urllib.request.Request(url() + "/api/quit", data=b"", headers={"X-Pearl": "1"})
        urllib.request.urlopen(req, timeout=10).close()
        print("Pearl Bot stopped.")
    except Exception:  # dashboard not answering: stop by PID
        for f in (BOT_PID, miner.PID_FILE):
            try:
                miner.kill_pid(int(f.read_text()))
            except (OSError, ValueError):
                pass
            f.unlink(missing_ok=True)
        print("Pearl Bot was not answering; stopped its processes.")


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if CFG_FILE.exists():
        CFG.update(json.loads(CFG_FILE.read_text(encoding="utf8")))
    if cmd == "setup":
        setup()
    elif cmd == "stop":
        stop()
    elif cmd == "run":
        if not CFG:
            sys.exit("No config.json yet: run start.bat (or python pearlbot.py setup) first.")
        run(quiet="--quiet" in sys.argv)
    else:
        print(__doc__)

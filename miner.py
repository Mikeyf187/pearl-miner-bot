"""Miner bot: installs SRBMiner from its official GitHub (SHA-256 checked), runs it, keeps it healthy, and LEARNS.

Learning (math only):
  - real hashrate and real watts: EWMA of what the miner API and nvidia-smi report (no guessing from spec sheets),
  - which miner build + settings earn most on THIS rig: a UCB1 bandit over (version, variant) arms, scored by
    profit per day in 30-minute trials. Arms that crash on start are marked broken and never retried.
Evolving: when a new miner release appears it is downloaded, checked and added as new arms; it has to beat the old
build in the bandit before it takes over. The two newest versions are kept.
"""
from __future__ import annotations

import csv
import hashlib
import io
import shutil
import subprocess
import time
import urllib.request
import zipfile
from collections import deque
from pathlib import Path

import brain

HERE = Path(__file__).resolve().parent
MINER_DIR = HERE / "miner"
PID_FILE = HERE / "memory" / "miner.pid"
REPO = "doktor83/SRBMiner-Multi"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

POOLS = {  # name: (stratum url, what goes in the wallet box, balance api or None)
    "kryptex": ("prl.kryptex.network:7048", "your PEARL address, or your Kryptex username to get paid in BTC", "kryptex"),
    "herominers": ("de.pearl.herominers.com:1200", "your PEARL address", None),
    "luckypool": ("pearl-eu2.luckypool.io:3360", "your PEARL address", None),
    "unmineable": ("stratum+ssl://pearlpow.unmineable.com:4444", "COIN:address  e.g. SOL:YourSolanaAddress (paid in that coin)", None),
}
DEFAULT_VARIANTS = {"default": "", "nvidia-only": "--disable-gpu-amd --disable-gpu-intel", "k2": "--pearl-k2"}
WARMUP_S, TRIAL_S, STALL_S = 180, 1800, 1200
START_FAIL_S = 120  # dying this soon after start = this build/setting does not work on this PC


AV_MSG = ("Windows antivirus blocked the miner (SRBMiner %s). Mining software is very often flagged. Whether to allow it "
          "is YOUR call: Windows Security > Virus & threat protection > Protection history. This bot never changes "
          "antivirus settings. If you allow it, press Resume.")


class Blocked(Exception):
    """A plain-English reason the miner can't run (shown on the dashboard and sent as an alert)."""


# ---------------------------------------------------------------- install
def latest_release() -> tuple[str, str, str]:
    d = brain.http_json(f"https://api.github.com/repos/{REPO}/releases/latest")
    a = next(a for a in d["assets"] if a["name"].endswith("-win64.zip"))
    if not str(a.get("digest", "")).startswith("sha256:"):
        raise Blocked("GitHub gave no SHA-256 for this miner download, so it was not installed.")
    return d["tag_name"], a["browser_download_url"], a["digest"].split(":", 1)[1]


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def find_exe(tag: str) -> Path | None:
    return next((MINER_DIR / tag).rglob("SRBMiner-MULTI.exe"), None) if (MINER_DIR / tag).exists() else None


def install(tag: str, url: str, digest: str) -> Path:
    if exe := find_exe(tag):
        return exe
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "pearl-bot-template"}), timeout=300) as r:
        data = r.read()
    if sha256(data) != digest.lower():
        raise Blocked(f"Miner {tag} download did not match GitHub's SHA-256, so it was thrown away. Try again later.")
    zipfile.ZipFile(io.BytesIO(data)).extractall(MINER_DIR / tag)
    time.sleep(3)  # give antivirus its look before we check
    exe = find_exe(tag)
    if not exe:
        raise Blocked(AV_MSG % tag)
    return exe


def installed() -> list[str]:
    tags = [p.name for p in MINER_DIR.iterdir() if p.is_dir() and find_exe(p.name)] if MINER_DIR.exists() else []
    return sorted(tags, key=lambda t: [int(x) if x.isdigit() else x for x in t.replace("-", ".").split(".")])


def prune(keep: int = 2) -> list[str]:
    old = installed()[:-keep]
    for t in old:
        shutil.rmtree(MINER_DIR / t, ignore_errors=True)
    return old


# ---------------------------------------------------------------- the machine
def gpus() -> list[dict]:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=index,name,temperature.gpu,power.draw,utilization.gpu",
                              "--format=csv,noheader,nounits"], capture_output=True, text=True, timeout=10,
                             creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return []
    rows = []
    for r in csv.reader(io.StringIO(out)):
        if len(r) >= 5:
            num = lambda s: float(s) if s.strip().replace(".", "", 1).isdigit() else 0.0
            rows.append({"id": int(num(r[0])), "name": r[1].strip(), "temp": num(r[2]), "watts": num(r[3]), "util": num(r[4])})
    return rows


def running_apps() -> set[str]:
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, timeout=10,
                             creationflags=NO_WINDOW).stdout
    except (OSError, subprocess.TimeoutExpired):
        return set()
    return {r[0].lower() for r in csv.reader(io.StringIO(out)) if r}


def parse_api(d: dict) -> dict:
    """SRBMiner's API JSON -> TH/s and shares. ponytail: reads algorithms[].hashrate.gpu.total (H/s); widen if a
    future SRBMiner moves it."""
    th, acc, rej, seen = 0.0, 0, 0, False
    for a in d.get("algorithms", []) if isinstance(d, dict) else []:
        hr = a.get("hashrate", {})
        g = hr.get("gpu", hr) if isinstance(hr, dict) else {}
        if isinstance(g, dict) and isinstance(g.get("total"), (int, float)):
            th, seen = th + g["total"] / 1e12, True
        sh = a.get("shares", {}) if isinstance(a.get("shares"), dict) else {}
        acc += int(sh.get("accepted", 0) or 0)
        rej += int(sh.get("rejected", 0) or 0)
    return {"th": th if seen else None, "accepted": acc, "rejected": rej}


def kill_pid(pid: int) -> None:
    subprocess.run(["taskkill", "/pid", str(pid), "/t", "/f"], capture_output=True, creationflags=NO_WINDOW)


def kill_stale() -> None:
    """A miner left over from a crashed bot: stop it, but only if that PID really is SRBMiner."""
    try:
        pid = int(PID_FILE.read_text())
    except (OSError, ValueError):
        return
    out = subprocess.run(["tasklist", "/fi", f"PID eq {pid}", "/fo", "csv", "/nh"], capture_output=True, text=True,
                         creationflags=NO_WINDOW).stdout.lower()
    if "srbminer" in out:
        kill_pid(pid)
    PID_FILE.unlink(missing_ok=True)


def build_args(cfg: dict, variant: str) -> list[str]:
    url = cfg["pool_url"]
    return ["--disable-cpu", "--algorithm", "pearlhash", "--pool", url, "--wallet", f"{cfg['wallet']}.{cfg.get('worker', 'rig1')}",
            "--api-enable", "--api-port", str(cfg.get("miner_api_port", 21550)), *variant.split()]


# ---------------------------------------------------------------- the supervisor (called every 15 s)
class Supervisor:
    def __init__(self, cfg: dict, alert, usd_per_th_day):
        self.cfg, self.alert, self.usd_per_th_day = cfg, alert, usd_per_th_day
        self.proc: subprocess.Popen | None = None
        self.arm: str | None = None
        self.arm_t = 0.0
        self.samples: list[float] = []
        self.hot = False
        self.hold = ""  # a pause that only Resume clears: "paused by you" or a crash loop
        self.profit_pause = False
        self.blocked = ""
        self.crashes: deque = deque(maxlen=10)
        self.acc = (0, time.time())
        self.status = "starting"
        self.last_install_try = 0.0
        self.variants = cfg.get("miner_variants") or DEFAULT_VARIANTS
        kill_stale()

    # --- arms ---------------------------------------------------------
    def arms(self) -> dict:
        b = brain.MEM["bandit"]
        for tag in installed():
            for v in self.variants:
                b.setdefault(f"{tag}|{v}", {"n": 0, "mean": 0.0, "fails": 0})
        live = {k for k in b if k.split("|")[0] in installed() and k.split("|")[1] in self.variants}
        return {k: b[k] for k in live}

    def ensure_installed(self) -> None:
        if not self.cfg.get("miner_consent"):
            raise Blocked("You didn't approve downloading the miner in setup. Run setup again to change that.")
        if time.time() - self.last_install_try > (86400 if installed() else 6 * 3600):  # new release check: daily
            self.last_install_try = time.time()
            try:
                tag, url, dg = latest_release()
                new = tag not in installed()
                install(tag, url, dg)
                self.blocked = ""
                if new:
                    for t in prune():
                        for k in [k for k in brain.MEM["bandit"] if k.startswith(t + "|")]:
                            del brain.MEM["bandit"][k]
                    brain.evolution(f"miner {tag} installed and added to the bandit (must beat the old build to take over)")
                    self.alert("miner_new", f"Miner {tag} installed (SHA-256 checked). The bandit will test it against the old one.")
            except Blocked as e:
                self.blocked = str(e)
                self.alert("miner_blocked", str(e))
            except Exception as e:  # GitHub down: keep whatever build we have
                self.blocked = f"Couldn't reach GitHub to get the miner ({e}). Will retry in 6 hours."
        if not installed():
            raise Blocked(self.blocked or "Miner not installed yet.")

    # --- process ------------------------------------------------------
    def start(self) -> None:
        arms = self.arms()
        if self.arm not in arms or arms[self.arm].get("broken"):
            self.arm = brain.ucb_pick(arms)
        if self.arm is None:
            raise Blocked("Every miner build/setting crashed on start on this PC. Check logs/miner.log.")
        tag, var = self.arm.split("|")
        exe = find_exe(tag)
        if exe is None:  # it was there at install time; antivirus took it since
            msg = AV_MSG % tag
            if msg != self.blocked:
                self.blocked = msg
                self.alert("miner_blocked", msg)
            raise Blocked(msg)
        log = open(HERE / "logs" / "miner.log", "ab")
        try:
            self.proc = subprocess.Popen([str(exe), *build_args(self.cfg, self.variants[var])], cwd=exe.parent,
                                         stdout=log, stderr=subprocess.STDOUT, creationflags=NO_WINDOW)
        except OSError as e:  # WinError 225 = Windows blocked it as a virus / unwanted software
            log.close()
            msg = AV_MSG % tag if getattr(e, "winerror", None) == 225 or "virus" in str(e).lower() else f"Couldn't start the miner: {e}"
            if msg != self.blocked:
                self.blocked = msg
                self.alert("miner_blocked", msg)
            raise Blocked(msg) from None
        PID_FILE.write_text(str(self.proc.pid))
        self.arm_t, self.samples, self.acc = time.time(), [], (0, time.time())

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            kill_pid(self.proc.pid)
        self.proc = None
        PID_FILE.unlink(missing_ok=True)

    def running(self) -> bool:
        return bool(self.proc and self.proc.poll() is None)

    # --- one tick -----------------------------------------------------
    def reasons(self, temps: list[float]) -> list[str]:
        r = []
        if self.hold:
            r.append(self.hold)
        watch = {a.lower() for a in self.cfg.get("pause_for", [])}
        r += [f"{a} is running" for a in sorted(watch & running_apps())]
        cap = float(self.cfg.get("temp_cap_c", 83))
        top = max(temps, default=0)
        if top >= cap and not self.hot:
            self.hot = True
            self.alert("hot", f"GPU at {top:.0f} C (cap {cap:.0f} C). Mining paused until it cools.")
        elif self.hot and top < cap - 8:
            self.hot = False
        if self.hot:
            r.append(f"too hot ({top:.0f} C)")
        if f := brain.flagged("pause_mining"):
            r.append(f"caution flag: {f['reason']}")
        if self.profit_pause:
            r.append("power costs more than mining earns right now")
        return r

    def tick(self) -> None:
        if self.proc and self.proc.poll() is not None:  # check for a crash before anything stops it on purpose
            self.proc = None
            self.crashed()
        g = gpus()
        why = self.reasons([x["temp"] for x in g])
        if not why:
            try:
                self.ensure_installed()
                if not self.running():
                    self.start()
            except Blocked as e:
                why.append(str(e))
        if why:
            self.stop()
            self.status = "paused: " + "; ".join(why)
            return
        self.status = f"mining with {self.arm}"
        self.sample(g)

    def crashed(self) -> None:
        arm = brain.MEM["bandit"].get(self.arm, {})
        if time.time() - self.arm_t < START_FAIL_S:  # died on start: this build/setting doesn't work here
            arm["fails"] = arm.get("fails", 0) + 1
            if arm["fails"] >= 2:
                arm["broken"] = True
                brain.evolution(f"arm {self.arm} marked broken (crashed on start twice)")
            self.arm = None
            return
        self.crashes.append(time.time())
        recent = [t for t in self.crashes if time.time() - t < 1800]
        if len(recent) >= 5:
            self.hold = "the miner kept crashing (5 times in 30 min). Check logs/miner.log, then press Resume"
            self.alert("crashloop", "Mining stopped: " + self.hold)
        else:
            self.alert("crash", "Miner crashed; restarted it.")

    def sample(self, g: list[dict]) -> None:
        try:
            api = parse_api(brain.http_json(f"http://127.0.0.1:{self.cfg.get('miner_api_port', 21550)}", timeout=5))
        except Exception:
            return
        now = time.time()
        if api["accepted"] > self.acc[0]:
            self.acc = (api["accepted"], now)
        if now - self.arm_t < WARMUP_S or api["th"] is None:
            return
        if now - self.acc[1] > STALL_S:
            self.alert("stall", "No accepted shares for 20 minutes; restarting the miner.")
            self.stop()
            return
        watts = sum(x["watts"] for x in g)
        n = brain.MEM["notes"]
        n["th"] = brain.ewma(n.get("th"), api["th"], 0.05)
        n["watts"] = brain.ewma(n.get("watts"), watts, 0.05)
        n["reject_pct"] = 100 * api["rejected"] / max(1, api["accepted"] + api["rejected"])
        usd = self.usd_per_th_day()
        if usd is not None:
            self.samples.append(api["th"] * usd - watts * 24 / 1000 * float(self.cfg.get("power_usd_kwh", 0.15)))
        if now - self.arm_t >= TRIAL_S and self.samples:
            brain.arm_update(brain.MEM["bandit"][self.arm], sum(self.samples) / len(self.samples))
            nxt = brain.ucb_pick(self.arms())
            if nxt != self.arm:
                brain.evolution(f"bandit: switching {self.arm} -> {nxt}")
                self.stop()
                self.arm = nxt
            else:
                self.arm_t, self.samples = now, []
            brain.save()

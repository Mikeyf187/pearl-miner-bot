"""Runs the miner supervisor against a FAKE SRBMiner (no download, no GPU load, ~1 minute). Prints OK or what broke.
    python simtest.py
"""
import os
import subprocess
import sys
import tempfile
import textwrap
import time
from pathlib import Path

import brain
import miner

tmp = Path(tempfile.mkdtemp())
brain.MEM_FILE, brain.EVO_LOG = tmp / "brain.json", tmp / "evolution.log"
miner.PID_FILE = tmp / "miner.pid"
brain.MEM = brain._blank()
miner.WARMUP_S, miner.TRIAL_S = 2, 6
(miner.HERE / "logs").mkdir(exist_ok=True)

fake = tmp / "fake_srb.py"
fake.write_text(textwrap.dedent("""
    import json, sys, time
    from http.server import BaseHTTPRequestHandler, HTTPServer
    if "--crash" in sys.argv: sys.exit(1)
    port, fast, t0 = int(sys.argv[sys.argv.index("--api-port") + 1]), "--fast" in sys.argv, time.time()
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            body = {"algorithms": [{"hashrate": {"gpu": {"total": 2.6e14 if fast else 2.0e14}},
                                    "shares": {"accepted": int((time.time() - t0) * 10), "rejected": 0}}]}
            self.send_response(200); self.end_headers(); self.wfile.write(json.dumps(body).encode())
    HTTPServer(("127.0.0.1", port), H).serve_forever()
"""))
bat = tmp / "SRBMiner-MULTI.bat"
bat.write_text(f'@"{sys.executable}" "{fake}" %*\n')
miner.installed = lambda: ["9.9.9"]
miner.find_exe = lambda tag: bat
temp = [60.0]
miner.gpus = lambda: [{"id": 0, "name": "fake", "temp": temp[0], "watts": 200.0, "util": 99}]
said = []
cfg = {"pool_url": "p:1", "wallet": "W", "worker": "t", "miner_consent": True, "temp_cap_c": 83, "power_usd_kwh": 0.15,
       "miner_api_port": 21599, "pause_for": ["pearlbot_fake_game.exe"],
       "miner_variants": {"slow": "", "fast": "--fast", "bad": "--crash"}}
sup = miner.Supervisor(cfg, lambda k, m: said.append(m), lambda: 0.0136)
sup.ensure_installed = lambda: None


def run(seconds):
    end = time.time() + seconds
    while time.time() < end:
        sup.tick()
        time.sleep(1)


try:
    run(70)
    b = brain.MEM["bandit"]
    assert b["9.9.9|bad"].get("broken"), "a setting that crashes on start must be marked broken"
    assert b["9.9.9|fast"]["n"] >= 1 and b["9.9.9|slow"]["n"] >= 1, "both working settings get tried"
    assert b["9.9.9|fast"]["mean"] > b["9.9.9|slow"]["mean"], "faster setting must score higher"
    assert brain.ucb_pick({k: v for k, v in b.items()}) == "9.9.9|fast" or b["9.9.9|fast"]["n"] < 3
    assert 200 <= brain.MEM["notes"]["th"] <= 260 and brain.MEM["notes"]["watts"] == 200.0, "learned hashrate/watts"
    temp[0] = 90
    sup.tick()
    assert not sup.running() and "too hot" in sup.status
    temp[0] = 80
    sup.tick()
    assert not sup.running(), "stays paused until 8 C under the cap"
    temp[0] = 70
    sup.tick()
    assert sup.running(), "resumes once cool"
    cfg["pause_for"] = [Path(sys.executable).name]  # this very process counts as "a game is running"
    sup.tick()
    assert not sup.running() and "is running" in sup.status, "pauses while a listed app runs"
    cfg["pause_for"] = []
    sup.profit_pause = True
    sup.tick()
    assert not sup.running() and "power costs more" in sup.status
    sup.profit_pause = False
    sup.hold = "paused by you"
    sup.tick()
    assert not sup.running()
    sup.hold = ""
    sup.tick()
    time.sleep(3)
    sup.arm_t -= 200  # pretend it's been running a while, then kill it
    subprocess.run(["taskkill", "/pid", str(sup.proc.pid), "/t", "/f"], capture_output=True)
    time.sleep(1)
    sup.tick()
    assert sup.running() and any("crashed; restarted" in m for m in said), "crash -> restart + alert"
    assert any("cools" in m for m in said), "overheat alert sent"
    sup.stop()
    sup.arm, real = None, miner.find_exe
    miner.find_exe = lambda tag: tmp / "not-there" / "SRBMiner-MULTI.exe"  # start fails like a blocked exe
    sup.tick()
    assert not sup.running() and "Couldn't start the miner" in sup.status, sup.status
    miner.find_exe = lambda tag: None
    sup.tick()
    assert "antivirus" in sup.status and any("antivirus" in m for m in said), "antivirus -> plain message + alert"
    miner.find_exe = real
    print("OK: miner supervisor checks passed")
finally:
    sup.stop()

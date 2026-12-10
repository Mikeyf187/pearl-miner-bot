# Pearl Bot

A self-contained bot that **mines Pearl (PRL)** on your NVIDIA GPU and runs a **learning arbitrage bot** on the side,
with one dashboard in your browser. It teaches itself: it measures your real hashrate, finds the miner settings that
pay most on *your* card, and re-tunes its trading thresholds every night.

Built to be handed to a friend. You give it your wallet in a short setup; you never touch the code.

---

## What you need
- **Windows** with an **NVIDIA GPU** (GTX 10-series / Pascal or newer).
- **Python 3.10 or newer** — get it from <https://www.python.org/downloads/> and tick *"Add python.exe to PATH"*,
  or run `winget install Python.Python.3.12` in PowerShell.
- A **Pearl wallet address** (or a pool username). Never a seed phrase — the setup refuses anything that looks like one.
- No libraries to install. It's all built into Python.

## Start it
1. Double-click **`start.bat`**.
2. The first run asks you a few questions (wallet, pool, electricity price, alerts). Press Enter to accept a default.
3. It opens the dashboard at <http://127.0.0.1:8765>. Leave the window running; mining and trading happen in the background.
4. To stop: **`stop.bat`**, or the *Stop bot* button on the dashboard.
5. To change settings later: **`setup.bat`**.

Tick the "start at login" option in setup if you want it to come back on by itself.

---

## The two bots

### Miner (Pearl / PRL)
Downloads **SRBMiner-MULTI** from its official GitHub, **checks the file's SHA-256** against GitHub's published hash
before it ever runs, then mines. It:
- learns your real **hashrate and watts** from the miner and `nvidia-smi` (not from a spec sheet),
- tries the miner's settings and **keeps the one that earns most on your card** (a bandit — it explores, then exploits),
- **pauses** when a GPU gets too hot, when a game or app you listed is running, or when the power costs more than the
  coins are worth, and **restarts** the miner if it crashes,
- updates itself when a new SRBMiner comes out — but the new build has to **beat the old one** before it takes over.

### Arbitrage (paper by default — no money at risk)
- **Mine vs buy:** every hour it works out what it costs you to mine one PEARL and compares that to the market price,
  so you know whether to mine it or just buy it.
- **Price gaps:** watches PEARL on MEXC, Gate, Kraken and Coinbase and spots when it's cheaper on one than another
  (after fees). On paper it records what each trade *would* have made.
- **Funding carry:** tracks funding rates on Hyperliquid perpetuals and paper-trades a classic carry.
- It **re-tunes its own thresholds every night**, keeping a change only if it also wins on recent data it hadn't seen.

**Nothing above spends real money.** Live trading is a separate opt-in (below).

---

## The brain (how it learns)
Everything it learns lives in the `memory/` folder, so it survives restarts:
- `memory/brain.json` — the numbers it has learned (hashrate, settings, bandit scores, price history).
- `memory/evolution.log` — a plain-English line for every change it ever makes, with the reason.
- `memory/ledger.jsonl` — every paper (and live) trade.

**Math runs everything.** There's an **optional AI advisor** you can switch on in setup (any OpenAI-style endpoint,
including a free local Ollama). The AI can only: write the daily summary, and make the bot *more* careful (pause
something for up to 48 h) when it spots real news like a hard fork. Its setting ideas have to pass the **same nightly
test** as the math's own — it never gets to override the math or add risk.

---

## Antivirus (important)
Antivirus flags **almost every** crypto miner. It's a false positive from how miners hammer the GPU — but Windows will
likely quarantine SRBMiner. In setup, if Microsoft Defender is your antivirus, the bot offers to add a **Defender folder
exclusion** for just the `miner/` folder. This:
- does **not** turn Defender off and changes nothing else — it tells Defender to skip that one folder,
- shows a **Windows admin (UAC) prompt** you have to approve — nothing happens behind your back,
- only ever holds the **SHA-256-verified official SRBMiner** release.

If you use another antivirus (Norton, McAfee…), add a folder exclusion for `miner/` yourself, or click *Allow* when it
warns you. The bot will **never** disable your antivirus. If the miner still gets removed, the dashboard tells you and
you decide.

---

## Live trading (optional, real money, OFF by default)
Setup can turn on **real** gap trading on MEXC, Gate and Kraken. Read this first:
- It uses money **you already keep on both exchanges** (USDT/USD *and* PEARL on each) and **never withdraws or moves
  coins** between them — so make your API keys **trade-only, no withdraw rights**, and lock them to your IP if you can.
  You rebalance by hand now and then.
- You set a **max $ per trade**, a **max $ per day**, a **max number of trades per day**, and a **minimum profit** per
  trade. A balance check runs before every trade.
- If **anything** unexpected happens — an order errors, or one leg fills while the other doesn't — it **HALTS** and only
  you can resume it from the dashboard.
- Keys are stored **encrypted with Windows DPAPI**: only your Windows account on this PC can read them. They never leave
  your machine except to sign requests to the exchange you chose.
- **It can still lose money.** A price gap can close in the split second between the two orders. The caps and the halt
  limit the damage; they do not remove the risk. Start with small caps.

To turn it on: `setup.bat` → answer yes to live trading → type `I UNDERSTAND` → paste trade-only keys for at least two
exchanges. Use the "check my keys" step to confirm them before trusting it.

---

## Is it worth it?
Mining pays roughly **$2–4 a day per good GPU** after power at the time of writing, and it moves with the PEARL price
and the network's difficulty — the dashboard shows you the live number for *your* rig, including a 7-day forecast. Some
days the honest answer is "buy it, don't mine it", and the bot will tell you so.

## Check it works (optional)
- `python selftest.py` — checks the math, the trading logic and the signing (instant, offline).
- `python simtest.py` — runs the miner controller against a fake miner (about a minute, no download, no GPU load).

## Files
`pearlbot.py` app + wizard · `miner.py` miner control · `arb.py` arbitrage · `live.py` real trading ·
`brain.py` memory + math + AI · `defender.py` the AV exclusion · `dashboard.html` the page.
Your `config.json`, `memory/`, `logs/` and the downloaded `miner/` stay on your PC and are git-ignored.

*A template built with Claude. Not financial advice. Mine and trade at your own risk; crypto can lose value.*

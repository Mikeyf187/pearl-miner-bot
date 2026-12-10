"""Add a Windows Defender FOLDER exclusion for the miner folder, so Defender stops quarantining SRBMiner.

What this does and does NOT do:
  - It adds an exclusion for ONE folder (the bot's miner/ folder) with `Add-MpPreference -ExclusionPath`.
  - It does NOT turn Defender off, does NOT touch real-time protection, and does NOT change any other setting.
  - It needs admin rights, so Windows shows a UAC prompt. The person approving that prompt is consenting; nothing
    happens silently. On another antivirus (Norton, McAfee, ...) this does nothing and the bot shows its message instead.
Only the setup wizard calls this, and only after the miner download's SHA-256 matched GitHub's published hash, so the
excluded folder holds the exact official release and nothing else.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _ps(script: str, elevated: bool = False) -> tuple[int, str]:
    if elevated:  # relaunch PowerShell as admin -> UAC prompt; -Wait so we see the result; $LASTEXITCODE out via exit
        inner = script.replace('"', '\\"')
        script = (f'$p = Start-Process powershell -Verb RunAs -Wait -PassThru -WindowStyle Hidden '
                  f'-ArgumentList \'-NoProfile\',\'-Command\',"{inner}"; exit $p.ExitCode')
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                       capture_output=True, text=True, timeout=120, creationflags=NO_WINDOW)
    return r.returncode, (r.stdout + r.stderr).strip()


def available() -> bool:
    """True only if Microsoft Defender is the active antivirus (so an exclusion would actually help)."""
    code, out = _ps("try { (Get-MpComputerStatus).AMRunningMode } catch { 'none' }")
    return code == 0 and out and out.lower() not in ("none", "")


def is_excluded(folder: Path) -> bool:
    target = str(folder.resolve()).rstrip("\\").lower()
    code, out = _ps("(Get-MpPreference).ExclusionPath -join [char]10")
    return code == 0 and any(line.strip().rstrip("\\").lower() == target for line in out.splitlines())


def _q(path: str) -> str:
    """Escape a path for a PowerShell single-quoted string (a ' in a folder name must become '')."""
    return path.replace("'", "''")


def add_exclusion(folder: Path) -> tuple[bool, str]:
    """Add the folder as a Defender exclusion (UAC prompt). Returns (ok, message for the user)."""
    folder.mkdir(parents=True, exist_ok=True)
    path = str(folder.resolve())
    q = _q(path)
    # Runs elevated: add the path, then verify it stuck. Exit 0 only if the path is present afterwards.
    code, _ = _ps(f"Add-MpPreference -ExclusionPath '{q}'; "
                  f"if ((Get-MpPreference).ExclusionPath -contains '{q}') {{ exit 0 }} else {{ exit 1 }}", elevated=True)
    if code == 0 and is_excluded(folder):
        return True, f"Added a Defender exclusion for {path}"
    if code == 1223:  # ERROR_CANCELLED: user clicked No on the UAC prompt
        return False, "You declined the admin prompt, so no exclusion was added. The miner may be quarantined."
    return False, f"Could not add the exclusion (code {code}). You can add it by hand: Windows Security > Virus & threat protection > Manage settings > Exclusions > Add folder > {path}"


def remove_exclusion(folder: Path) -> tuple[bool, str]:
    path = str(folder.resolve())
    code, _ = _ps(f"Remove-MpPreference -ExclusionPath '{_q(path)}'", elevated=True)
    return code == 0, (f"Removed the Defender exclusion for {path}" if code == 0 else f"Could not remove it (code {code}).")

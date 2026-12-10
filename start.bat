@echo off
rem Pearl Bot: double-click to start. First run asks a few questions, then it runs in the background
rem and opens the dashboard in your browser. stop.bat (or the Stop button on the dashboard) stops it.
cd /d "%~dp0"
set PY=
set PYW=
where py >nul 2>nul && (set "PY=py -3" & set "PYW=pyw -3")
if not defined PY where python >nul 2>nul && (set "PY=python" & set "PYW=pythonw")
if not defined PY goto nopython
if not exist config.json (
  %PY% pearlbot.py setup
  if not exist config.json ( echo Setup did not finish. & pause & exit /b 1 )
)
start "" %PYW% pearlbot.py run %*
exit /b 0

:nopython
echo Pearl Bot needs Python 3.10 or newer.
echo Install it from https://www.python.org/downloads/  (tick "Add python.exe to PATH")
echo or open PowerShell and run:  winget install Python.Python.3.12
pause
exit /b 1

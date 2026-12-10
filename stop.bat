@echo off
cd /d "%~dp0"
where py >nul 2>nul && (py -3 pearlbot.py stop & goto done)
python pearlbot.py stop
:done
timeout /t 3 >nul

@echo off
rem Change Pearl Bot settings (wallet, pool, alerts, AI advisor). Enter keeps each current value.
cd /d "%~dp0"
where py >nul 2>nul && (py -3 pearlbot.py setup & goto done)
python pearlbot.py setup
:done
echo Restart the bot (stop.bat, then start.bat) to use the new settings.
pause

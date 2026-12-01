@echo off
rem Run one auto-trading cycle and append the output to state\cron.log
set "ROOT=%~dp0..\.."
cd /d "%ROOT%"
if not exist state mkdir state
echo ==== %date% %time% ==== >> state\cron.log
".venv\Scripts\python.exe" -m autotrader run >> state\cron.log 2>&1

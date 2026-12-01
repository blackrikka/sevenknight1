@echo off
rem Register run_trading.bat to run every weekday at 09:30 (PC must be on and logged in)
schtasks /create /tn "sevenknight-trading" /tr "\"%~dp0run_trading.bat\"" /sc weekly /d MON,TUE,WED,THU,FRI /st 09:30 /f
schtasks /query /tn "sevenknight-trading"
echo.
echo To stop trading at any time: python -m autotrader stop   (or run unregister_trading.bat)
pause

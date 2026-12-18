@echo off
title Discord Conversation Catalog Server
cd /d "%~dp0"
echo Starting Discord Conversation Catalog on all LAN interfaces (0.0.0.0:8765)...
echo Tip: To require a passcode, run: python server.py --passcode YOUR_SECRET
echo.
python server.py --host 0.0.0.0 --port 8765 %*
pause

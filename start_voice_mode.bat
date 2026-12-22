@echo off
title Jarvis + UpDive Voice Mode (Hey Jarvis)
cd /d "%~dp0"
echo Starting Jarvis + UpDive Voice Mode (Wake Word: "Hey Jarvis" or Ctrl+Alt+V)...
uv run --python 3.12 python voice_mode.py %*
pause

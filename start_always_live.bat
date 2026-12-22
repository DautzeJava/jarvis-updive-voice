@echo off
title Jarvis + UpDive Always-Live Mode
cd /d "%~dp0"
echo Starting Jarvis + UpDive in ALWAYS-LIVE continuous recording mode...
uv run --python 3.12 python voice_mode.py --always-live %*
pause

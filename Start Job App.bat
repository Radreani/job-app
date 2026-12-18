@echo off
rem Double-click to open the Job App in your browser. Close this window to stop it.
cd /d "%~dp0"
title Job App (close this window to stop)
".venv\Scripts\python.exe" webapp.py
pause

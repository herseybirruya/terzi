@echo off
rem Double-click this file to start Terzi (Windows). The first start installs what it needs.
cd /d "%~dp0"
where py >nul 2>nul
if errorlevel 1 (python start.py) else (py start.py)
pause

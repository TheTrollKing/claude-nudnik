@echo off
rem claude-nudnik desktop UI launcher.
rem Runs with python, not pythonw, ON PURPOSE: pythonw discards stderr, so a failure
rem shows as nothing happening at all. The console is the price of ever seeing an error.
setlocal
cd /d "%~dp0"
where python >nul 2>&1
if errorlevel 1 (
  echo Python was not found on PATH. Install Python 3.8+ or add it to PATH.
  pause
  exit /b 1
)
python "src\claude_nudnik\gui.py" %*
if errorlevel 1 (
  echo.
  echo claude-nudnik-ui stopped with an error. The lines above say why.
  pause
)

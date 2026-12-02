@echo off
rem Incremental setup: dependencies, tests, frontend build, EXE packaging.
rem After this finishes, double-click nine-quarter.exe to run the project.
rem ASCII only on purpose: cmd.exe parses non-ASCII batch files unreliably.
setlocal
cd /d "%~dp0"

if not defined NQ_BOOTSTRAPPED (
  echo [0/2] Check and install Python / Node.js prerequisites
  powershell -NoProfile -ExecutionPolicy Bypass -File "scripts\bootstrap-prereqs.ps1"
  if errorlevel 1 goto :fail
  exit /b 0
)

echo [1/2] Python virtual environment
if not exist ".venv\Scripts\python.exe" py -3.12 -m venv .venv 2>nul
if not exist ".venv\Scripts\python.exe" python -m venv .venv
if not exist ".venv\Scripts\python.exe" (
  echo ERROR: Python not found. Install Python 3.12 from python.org, then rerun.
  goto :fail
)

echo [2/2] Incremental build
".venv\Scripts\python.exe" scripts\incremental_build.py
if errorlevel 1 goto :fail

echo.
echo Done. Double-click nine-quarter.exe to start.
echo First run shows a wizard: data backfill, AI config, then start services.
pause
exit /b 0

:fail
echo.
echo Setup failed. Read the messages above.
pause
exit /b 1

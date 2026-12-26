@echo off
rem Street Speed on Windows: sets itself up the first time, then runs and restarts if it stops.
cd /d "%~dp0.."
if not exist ".venv\Scripts\python.exe" (
  echo Setting up Python packages, this takes a few minutes the first time...
  py -3 -m venv .venv || python -m venv .venv
  ".venv\Scripts\python.exe" -m pip install --upgrade pip
  ".venv\Scripts\python.exe" -m pip install -r requirements.txt
)
:run
".venv\Scripts\python.exe" -u street_speed\main.py >> street_speed.log 2>&1
timeout /t 30 /nobreak >nul
goto run

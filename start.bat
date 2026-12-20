@echo off
rem Scribe launcher for Windows: double-click this file.
rem It checks Python, prepares a private environment (first time only), then opens the setup page.
cd /d "%~dp0"
title Scribe

set "PY="
py -3.11 --version >nul 2>&1 && set "PY=py -3.11"
if not defined PY ( python --version >nul 2>&1 && python -c "import sys; sys.exit(sys.version_info < (3, 11))" && set "PY=python" )
if not defined PY (
  echo Scribe needs Python 3.11 or newer, and it was not found.
  echo Install it from https://www.python.org/downloads/  ^(tick "Add python.exe to PATH"^), then double-click this file again.
  pause
  exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Preparing Scribe for the first time. This takes a few minutes...
  %PY% -m venv .venv || goto :fail
)
echo Checking installation...
".venv\Scripts\python.exe" -m pip install -q -e ".[setup]" || goto :fail

echo Opening the Scribe setup page. Leave this window open while you use it.
".venv\Scripts\scribe.exe" setup
if errorlevel 1 goto :fail
exit /b 0

:fail
echo.
echo Something went wrong. Read the message above, fix it, and double-click this file again.
pause
exit /b 1

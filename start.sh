#!/usr/bin/env bash
# Scribe launcher for macOS / Linux. Run it with:  bash start.sh
# (or `chmod +x start.sh` once and double-click / run ./start.sh).
# It checks Python, prepares a private environment (first time only), then opens the setup page.
cd "$(dirname "$0")" || exit 1

PY=""
for c in python3.13 python3.12 python3.11 python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then PY="$c"; break; fi
done
if [ -z "$PY" ]; then
  echo "Scribe needs Python 3.11 or newer, and it was not found."
  echo "Install it from https://www.python.org/downloads/ and run this file again."
  read -r -p "Press Enter to close." _; exit 1
fi

fail() { echo; echo "Something went wrong. Read the message above, fix it, and run this file again."; read -r -p "Press Enter to close." _; exit 1; }

if [ ! -x .venv/bin/python ]; then
  echo "Preparing Scribe for the first time. This takes a few minutes..."
  "$PY" -m venv .venv || fail
fi
echo "Checking installation..."
.venv/bin/python -m pip install -q -e ".[setup]" || fail

echo "Opening the Scribe setup page. Leave this window open while you use it."
.venv/bin/scribe setup || fail

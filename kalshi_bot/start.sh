#!/usr/bin/env bash
# Creates the virtual environment on first run, checks Kalshi, then runs the bot
# and restarts it if it crashes. Stop with Ctrl+C.
set -euo pipefail
cd "$(dirname "$0")"
PYTHON=${PYTHON:-python3}
"$PYTHON" -c 'import sys; sys.exit(sys.version_info < (3, 10))' || { echo "Python 3.10+ is required"; exit 1; }
[ -d .venv ] || "$PYTHON" -m venv .venv
.venv/bin/pip install -q -r requirements.txt
[ -f .env ] || { cp .env.example .env; echo "Created .env from .env.example - edit it to add keys."; }
.venv/bin/python run.py verify
while true; do
  status=0
  .venv/bin/python run.py serve || status=$?
  # 0 = normal shutdown, 2 = configuration error, 130 = Ctrl+C
  case $status in 0|2|130) exit $status ;; esac
  echo "Bot stopped with status $status; restarting in 10s..."
  sleep 10
done

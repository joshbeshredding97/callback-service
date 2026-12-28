#!/usr/bin/env bash
# macOS / Linux launcher. Creates a virtualenv on first run, then starts the dashboard.
set -e
cd "$(dirname "$0")"
[ -d .venv ] || python3 -m venv .venv
.venv/bin/pip install -q -r requirements.txt
[ -f frontend/dist/index.html ] || (cd frontend && npm install && npm run build)
exec .venv/bin/python run.py

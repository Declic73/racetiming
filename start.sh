#!/usr/bin/env bash
# Start the decoder collector and the web app. Open http://localhost:8000 (or this PC's IP from another screen).
# Usage: ./start.sh [decoder-ip]
set -euo pipefail
cd "$(dirname "$0")"
PY=.venv/bin/python

$PY manage.py migrate --noinput
$PY manage.py collect "$@" &
COLLECTOR=$!
trap 'kill "$COLLECTOR" 2>/dev/null; wait "$COLLECTOR" 2>/dev/null' EXIT
$PY manage.py runserver 0.0.0.0:8000 --noreload

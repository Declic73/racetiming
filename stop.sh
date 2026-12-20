#!/usr/bin/env bash
# Stop the web app and the decoder collector started with ./start.sh from this folder.
# Usage: ./stop.sh
set -euo pipefail
cd "$(dirname "$0")"
HERE=$(pwd -P)

# start.sh, its web server and its collector: found by command, kept only when running in this folder.
pids=()
for pattern in "manage.py runserver" "manage.py collect" "start.sh"; do
  for pid in $(pgrep -f "$pattern" || true); do
    [ "$(readlink "/proc/$pid/cwd" 2>/dev/null)" = "$HERE" ] && pids+=("$pid")
  done
done
if [ ${#pids[@]} -eq 0 ]; then
  echo "Race timing is not running."
  exit 0
fi

kill "${pids[@]}" 2>/dev/null || true
for _ in $(seq 50); do  # up to 5 s for a clean stop
  alive=()
  for pid in "${pids[@]}"; do kill -0 "$pid" 2>/dev/null && alive+=("$pid"); done
  if [ ${#alive[@]} -eq 0 ]; then
    echo "Race timing stopped."
    exit 0
  fi
  sleep 0.1
done
kill -9 "${alive[@]}" 2>/dev/null || true
echo "Race timing stopped (forced)."

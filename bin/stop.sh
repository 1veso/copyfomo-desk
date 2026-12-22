#!/usr/bin/env bash
cd "$(dirname "$0")/.." || exit 1
touch data/STOP
[ -f data/watchdog.pid ] && kill -TERM "$(cat data/watchdog.pid 2>/dev/null)" 2>/dev/null
[ -f data/desk.pid ] && kill -TERM "$(cat data/desk.pid 2>/dev/null)" 2>/dev/null
[ -f data/supervisor.pid ] && kill -TERM "$(cat data/supervisor.pid 2>/dev/null)" 2>/dev/null
for i in $(seq 1 20); do
  alive=0
  for pf in data/desk.pid data/supervisor.pid data/watchdog.pid; do
    if [ -f "$pf" ] && kill -0 "$(cat "$pf" 2>/dev/null)" 2>/dev/null; then
      alive=1
    fi
  done
  if [ "$alive" -eq 0 ]; then
    rm -f data/desk.pid data/supervisor.pid data/watchdog.pid
    echo "stopped"
    exit 0
  fi
  sleep 1
done
echo "still alive; check data/*.pid"
exit 1

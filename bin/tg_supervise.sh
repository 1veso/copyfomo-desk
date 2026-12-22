#!/bin/bash
# Self-restarting wrapper for tg_monitor.py (single instance via flock)
cd "$(dirname "$0")/.." || exit 1
exec 9>data/tg_monitor.lock
flock -n 9 || { echo "tg_supervise already running"; exit 0; }
echo $$ > data/tg_supervise.pid
while true; do
  python3 bin/tg_monitor.py >> logs/tg_monitor.log 2>&1 &
  echo $! > data/tg_monitor.pid
  wait $!
  echo "$(date '+%F %T %Z') tg_monitor exited rc=$?, restarting in 5s" >> logs/tg_monitor.log
  sleep 5
done

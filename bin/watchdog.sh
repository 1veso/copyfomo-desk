#!/usr/bin/env bash
# Mutual watchdog: respawns bin/supervise.sh within ~1-2s if supervisor dies unexpectedly.
cd "$(dirname "$0")/.." || exit 1
mkdir -p logs data

exec 8>data/watchdog.lock
if ! flock -n 8; then
  exit 0
fi
echo $$ > data/watchdog.pid
trap 'rm -f data/watchdog.pid' EXIT

while [ ! -f data/STOP ]; do
  if [ ! -f data/DEPLOY.lock ]; then
    SPID="$(cat data/supervisor.pid 2>/dev/null)"
    if [ -z "$SPID" ] || ! kill -0 "$SPID" 2>/dev/null; then
      echo "$(date '+%F %T %Z') watchdog: supervisor missing/dead; respawning" >> logs/supervisor.log
      setsid nohup bash bin/supervise.sh > /dev/null 2>&1 < /dev/null &
      sleep 2
    fi
  fi
  sleep 1
done

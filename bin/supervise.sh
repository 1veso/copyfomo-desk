#!/usr/bin/env bash
# Self-healing supervisor for Copyfomo paper desk.
# Holds flock on data/supervisor.lock (fd 9 closed in children), restarts daemon in 1s on crash,
# adopts live orphan daemon if supervisor itself was respawned, and guards watchdog.sh.
cd "$(dirname "$0")/.." || exit 1
mkdir -p logs data

exec 9>data/supervisor.lock
if ! flock -n 9; then
  exit 0
fi
echo $$ > data/supervisor.pid

ensure_watchdog() {
  [ -f data/STOP ] || [ -f data/DEPLOY.lock ] && return 0
  if [ ! -f data/watchdog.pid ] || ! kill -0 "$(cat data/watchdog.pid 2>/dev/null)" 2>/dev/null; then
    echo "$(date '+%F %T %Z') supervisor: respawning watchdog" >> logs/supervisor.log
    setsid nohup bash bin/watchdog.sh > /dev/null 2>&1 < /dev/null 9>&- &
  fi
}

# Background watchdog guard (closes fd 9 so it never holds supervisor.lock!)
(
  exec 9>&-
  PARENT_PID=$$
  while [ ! -f data/STOP ] && kill -0 "$PARENT_PID" 2>/dev/null; do
    sleep 2
    ensure_watchdog
  done
) &
GUARD_PID=$!
trap 'kill "$GUARD_PID" 2>/dev/null; rm -f data/supervisor.pid' EXIT

while [ ! -f data/STOP ]; do
  if [ -f data/DEPLOY.lock ]; then
    sleep 1
    continue
  fi
  ensure_watchdog
  if [ -f data/desk.pid ]; then
    DPID="$(cat data/desk.pid 2>/dev/null)"
    if [ -n "$DPID" ] && kill -0 "$DPID" 2>/dev/null; then
      echo "$(date '+%F %T %Z') supervisor: adopted running daemon pid=$DPID" >> logs/supervisor.log
      while [ ! -f data/STOP ] && [ ! -f data/DEPLOY.lock ] && kill -0 "$DPID" 2>/dev/null; do
        sleep 1
      done
      if [ -f data/STOP ] || [ -f data/DEPLOY.lock ]; then
        continue
      fi
      echo "$(date '+%F %T %Z') supervisor: adopted daemon pid=$DPID exited" >> logs/supervisor.log
      sleep 1
      continue
    fi
  fi
  echo "$(date '+%F %T %Z') supervisor: starting daemon" >> logs/supervisor.log
  python3 -u -m desk.daemon >> logs/daemon.out 2>&1 9>&-
  rc=$?
  echo "$(date '+%F %T %Z') supervisor: daemon exited rc=$rc" >> logs/supervisor.log
  [ -f data/STOP ] && break
  [ -f data/DEPLOY.lock ] && continue
  sleep 1
done

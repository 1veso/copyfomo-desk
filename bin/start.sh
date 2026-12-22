#!/usr/bin/env bash
cd "$(dirname "$0")/.." || exit 1
mkdir -p logs data
rm -f data/STOP data/DEPLOY.lock
if [ ! -f data/supervisor.pid ] || ! kill -0 "$(cat data/supervisor.pid 2>/dev/null)" 2>/dev/null; then
  setsid nohup bash bin/supervise.sh > /dev/null 2>&1 < /dev/null &
fi
if [ ! -f data/watchdog.pid ] || ! kill -0 "$(cat data/watchdog.pid 2>/dev/null)" 2>/dev/null; then
  setsid nohup bash bin/watchdog.sh > /dev/null 2>&1 < /dev/null &
fi
sleep 2
PORT="${CFD_PORT:-8797}"
echo "started supervisor=$(cat data/supervisor.pid 2>/dev/null) watchdog=$(cat data/watchdog.pid 2>/dev/null) daemon=$(cat data/desk.pid 2>/dev/null); dashboard http://127.0.0.1:${PORT}/"

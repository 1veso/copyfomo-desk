#!/bin/bash
cd "$(dirname "$0")/.." || exit 1
mkdir -p logs data
setsid nohup bin/tg_supervise.sh >/dev/null 2>&1 < /dev/null &
sleep 1; echo "started tg_supervise pid=$(cat data/tg_supervise.pid 2>/dev/null)"

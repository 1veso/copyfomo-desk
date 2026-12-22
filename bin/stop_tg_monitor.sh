#!/bin/bash
cd "$(dirname "$0")/.." || exit 1
[ -f data/tg_supervise.pid ] && kill "$(cat data/tg_supervise.pid)" 2>/dev/null
[ -f data/tg_monitor.pid ] && kill "$(cat data/tg_monitor.pid)" 2>/dev/null
echo stopped

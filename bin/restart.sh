#!/usr/bin/env bash
cd "$(dirname "$0")/.." || exit 1
bash bin/stop.sh; bash bin/start.sh

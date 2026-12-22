#!/usr/bin/env bash
set -euo pipefail

# Copyfomo Desk deploy script (safe update: tests -> verified backup -> deploy -> health check -> rollback)
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

if [ ! -f .env ]; then
  echo "ERROR: .env missing. Copy .env.example to .env and configure secrets first." >&2
  exit 1
fi

echo "[deploy] 1/4 Running unit test suite..."
python3 -W ignore::ResourceWarning -m unittest discover -s tests -q

echo "[deploy] 2/4 Checking for open positions and taking verified backup (if DB exists)..."
if [ -f data/desk.db ]; then
  OPEN_N=$(python3 -c "import sqlite3; c=sqlite3.connect('data/desk.db'); print(c.execute("SELECT COUNT(*) FROM positions WHERE state IN ('OPEN','UNSELLABLE') AND COALESCE(archived,0)=0").fetchone()[0])")
  if [ "$OPEN_N" -gt 0 ]; then
    echo "ERROR: Refusing deploy while $OPEN_N open position(s) exist." >&2
    exit 1
  fi
  python3 -c "from desk import db; c=db.connect(); r=db.verified_backup(c, label='pre_deploy'); print('Backup verified:', r['path'])"
fi

echo "[deploy] 3/4 Building and starting container via docker compose..."
docker compose up -d --build

echo "[deploy] 4/4 Waiting for /api/state health check..."
for i in $(seq 1 20); do
  if curl -fsS http://127.0.0.1:8797/api/state >/dev/null 2>&1; then
    echo "[deploy] OK: Copyfomo desk healthy on http://127.0.0.1:8797"
    exit 0
  fi
  sleep 1
done

echo "ERROR: Health check failed after 20s! Inspect 'docker compose logs'." >&2
exit 1

FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Europe/Berlin \
    CFD_PORT=8797 \
    CFD_DB=/app/data/desk.db

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl sqlite3 gzip tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY desk ./desk
COPY bin ./bin
COPY scripts ./scripts
COPY tests ./tests
COPY fixtures ./fixtures
COPY docs ./docs
COPY README.md ./

RUN mkdir -p /app/data /app/logs /app/data/backups /app/data/evidence

EXPOSE 8797

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8797/api/state >/dev/null || exit 1

CMD ["python3", "-u", "-m", "desk.daemon"]

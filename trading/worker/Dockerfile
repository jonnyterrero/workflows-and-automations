# Autonomous trading worker — Railway / container deploy
# Build context: repository root (so config/ and trading/* are reachable).
# Does not modify root render.yaml (Render keeps serving trading-intelligence-agent).
FROM python:3.12-slim

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

COPY trading/core /app/core
COPY trading/adapters /app/adapters
COPY trading/worker /app/worker
COPY config/public-sleeve-policy.yaml /app/config/public-sleeve-policy.yaml

WORKDIR /app/worker

RUN pip install --no-cache-dir -e /app/core -e /app/adapters -e /app/worker

ENV PYTHONUNBUFFERED=1 \
    EXECUTION_MODE=paper \
    DATABASE_URL=sqlite+aiosqlite:///./data/trading_core.db \
    LOOP_INTERVAL_SECONDS=30 \
    HEALTH_HOST=0.0.0.0 \
    HEALTH_PORT=8080 \
    POLICY_PATH=/app/config/public-sleeve-policy.yaml

RUN mkdir -p /app/worker/data

EXPOSE 8080

CMD ["python", "-m", "trading_worker.runner"]

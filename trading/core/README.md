# Trading Core — Autonomous Multi-Venue Platform (Phase 1)

Shared domain models, risk/circuit-breaker engine, and SQLAlchemy ledger used by
`trading/adapters/` and `trading/worker/`. Existing projects
(`trading-intelligence-agent`, `pilot-engine`) and root `render.yaml` are untouched.

## Architecture

```
Strategy  →  RiskEngine  →  Ledger  →  VenueAdapter
                │              │
                │              ├─ order_intents (state machine)
                │              ├─ fills / positions
                │              ├─ equity_snapshots
                │              ├─ risk_events (+ kill switch)
                │              └─ strategy_runs
                └─ sizing, daily loss, drawdown halt,
                   fee/edge floor, protected sells, LIVE lock
```

**Venues:** Kalshi · OKX US · Polymarket US · Public.com (+ Paper)

**Modes:** `PAPER` (default) · `DEMO` · `LIVE` (rejected unless `LIVE_ENABLED` + Stage 0→1 graduation)

**Order states:** `PROPOSED` → `RISK_CHECKED` → `PREFLIGHTED` → `SUBMITTED` → `FILLED`  
(or `REJECTED` / `CANCELED`)

## Local paper run (zero API keys)

```bash
cd trading/worker
python -m venv .venv && source .venv/bin/activate
pip install -e ../core -e ../adapters -e ".[dev]"
export EXECUTION_MODE=paper
export DATABASE_URL=sqlite+aiosqlite:///./data/trading_core.db
python -m trading_worker.runner
```

Then:

- `curl localhost:8080/health`
- `curl localhost:8080/status` — mode, strategies, kill-switch, paper equity

Run a single cycle in Python:

```python
import asyncio
from trading_core.config import PlatformSettings
from trading_worker.runner import AutonomousWorker

async def main():
    w = AutonomousWorker(settings=PlatformSettings(execution_mode="paper"))
    await w.setup()
    print(await w.run_once())
    await w.ledger.dispose()

asyncio.run(main())
```

## Kalshi Demo setup

1. Create a Kalshi **Demo** API key and download the RSA private key.
2. Export:

```bash
export EXECUTION_MODE=demo
export KALSHI_API_KEY_ID=...
export KALSHI_PRIVATE_KEY_PEM="-----BEGIN RSA PRIVATE KEY-----\n...\n-----END RSA PRIVATE KEY-----"
# optional path form:
# export KALSHI_PRIVATE_KEY_PATH=/secure/kalshi-demo.pem
export KALSHI_BASE_URL=https://demo-api.kalshi.co/trade-api/v2
export KALSHI_ALLOW_PRODUCTION=false   # production URLs are refused unless true
export STAGE0_SYMBOL=<demo-market-ticker>
```

`KalshiAdapter` signs requests with RSA-PSS (SHA-256) over `{timestamp}{METHOD}{path}`.

## Risk guardrails (summary)

| Control | Behavior |
|---------|----------|
| Position sizing | Dynamic % of equity + Stage 1 `$50` ceiling (from sleeve policy defaults) |
| Stage 0 `$0` equity | Allowed in PAPER/DEMO with tiny starter size |
| Daily loss / max DD | Trips persisted kill switch; blocks new orders until `POST /admin/reset-kill-switch` |
| Fee / edge floor | Crypto keeps **10%** expected-move floor from `config/public-sleeve-policy.yaml` |
| Protected positions | Dividend basket + Pelosi/congress symbols — sells rejected |
| LIVE lock | Requires `LIVE_ENABLED`/`RISK_LIVE_ENABLED` **and** graduation gates |

## Railway deployment

1. New Railway service from this repo (do **not** change Render `render.yaml`).
2. Dockerfile: `trading/worker/Dockerfile` with **repo-root** build context.
3. Optional: copy `trading/worker/railway.toml` settings into the Railway service.
4. Set env vars from `trading/worker/.env.example`. Prefer Railway Postgres via `DATABASE_URL`
   (async drivers `postgresql+asyncpg://` are normalized automatically).
5. Health check path: `/health`.

```bash
# local image build from repo root
docker build -f trading/worker/Dockerfile -t trading-worker .
docker run --rm -p 8080:8080 -e EXECUTION_MODE=paper trading-worker
```

## Tests

From `trading/worker` (or each package):

```bash
pip install -e ../core -e ../adapters -e ".[dev]"
pytest ../core/tests ../adapters/tests tests -q
```

## Layout

```
trading/core/          # models, risk, ledger  (this package)
trading/adapters/      # Paper, Kalshi, stubs
trading/worker/        # async runner + FastAPI /health|/status
config/public-sleeve-policy.yaml   # protected symbols + crypto fee floor source
```

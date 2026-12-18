# Deploy autonomous trading worker

Phase 4 worker is cloud-ready for paper/demo Stage 0 across **all four venues**,
with **agent-state** watchlist/overlap guards and optional **live public market data**
so paper fills can price off real-world quotes without private API keys.

Build context is the **repository root** (not `trading/worker/` alone).

Two free-tier friendly paths:

| Path | Best for | Tick cadence |
|------|----------|--------------|
| **Neon Postgres + Vercel** (below) | Serverless dashboard + cron, $0 Hobby | Vercel Hobby: 1×/day; optional GitHub Actions every 15m |
| **Railway** (container) | Always-on loop with Dockerfile | Continuous `LOOP_INTERVAL_SECONDS` |

## Free Tier: Neon Postgres + Vercel

Serverless FastAPI entrypoint: [`api/index.py`](../api/index.py) (repo root).
Routes reuse the same dashboard and read APIs as the Railway worker, plus an
authenticated Stage 0 tick at `/api/cron/tick`.

### 1. Neon Postgres

1. Create a free Neon project → copy the connection string.
2. Prefer the **pooled** connection string for serverless.
3. Either `postgres://…` or `postgresql://…` works — the ledger normalizes to
   `postgresql+asyncpg://…` and adds `sslmode=require`.

### 2. Vercel project

1. Import this GitHub repo into Vercel (root directory = repo root).
2. Vercel installs PyPI deps from [`requirements.txt`](../requirements.txt) and loads
   `api/index.py` (local `trading_*` packages are imported via `sys.path`, not path installs).
3. [`vercel.json`](../vercel.json) registers a Hobby-safe cron:

```json
{ "path": "/api/cron/tick", "schedule": "0 14 * * *" }
```

(daily 14:00 UTC — Hobby allows at most one cron per day).

4. Set environment variables (Production):

```bash
DATABASE_URL=postgresql://…@…neon.tech/…?sslmode=require
EXECUTION_MODE=paper
ENABLED_STRATEGIES=stage0_kalshi,stage0_okx_crypto,stage0_polymarket_us,stage0_public_rebalance
ADMIN_API_TOKEN=<long-random-secret>
CRON_SECRET=<long-random-secret>          # Vercel sends Authorization: Bearer automatically
LIVE_FEEDS_ENABLED=true                   # optional public quotes
# TRADING_JOURNAL_PATH defaults to /tmp/trading-journal.jsonl when VERCEL=1
# AGENT_STATE_REPO=jonnyterrero/agent-state
# GITHUB_TOKEN=…
```

5. Deploy. Open the deployment URL:
   - `/` — mobile HTML dashboard
   - `/health`, `/status`, `/portfolio`, `/journal`, …
   - `GET|POST /api/cron/tick` — one Stage 0 tick (Bearer `CRON_SECRET` or `ADMIN_API_TOKEN`)

Manual tick:

```bash
curl -fsS -H "Authorization: Bearer $CRON_SECRET" \
  "https://YOUR_DEPLOYMENT.vercel.app/api/cron/tick"
```

Trip kill switch:

```bash
curl -X POST "$HOST/admin/kill-switch" \
  -H "Authorization: Bearer $ADMIN_API_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"reason":"operator_pause"}'
```

### 3. Optional: GitHub Actions every 15 minutes

Vercel Hobby only fires cron once per day. For denser paper ticks, enable
[`.github/workflows/stage0-tick.yml`](../.github/workflows/stage0-tick.yml):

1. Repo → Settings → Secrets → Actions:
   - `VERCEL_CRON_URL` = `https://YOUR_DEPLOYMENT.vercel.app/api/cron/tick`
   - `CRON_SECRET` = same value as the Vercel env var
2. Workflow runs on `*/15 * * * *` and `workflow_dispatch`.
3. If secrets are unset, the job **exits 0** with a notice (no failed spam).

### Serverless notes

- `SQLALCHEMY_NULL_POOL=1` is set automatically on Vercel so invocations do not
  leak Postgres connections; non-Vercel Postgres uses `pool_pre_ping=True`.
- Journal writes go to `/tmp/trading-journal.jsonl` when `VERCEL=1` and
  `TRADING_JOURNAL_PATH` is unset (avoids `EROFS` on the read-only FS).
- `EXECUTION_MODE` defaults to `paper` on Vercel; live trading stays on Railway
  / supervised sessions only.

## 5-minute Railway launch (paper + live feeds)

1. New Railway project → **Empty project**.
2. Add a **PostgreSQL** plugin (optional but recommended for persistence).
3. Add a service from this GitHub repo.
4. Service settings:
   - **Root Directory**: leave empty (repo root)
   - **Dockerfile path**: `trading/worker/Dockerfile`
   - Or rely on `trading/worker/railway.toml` (`dockerfilePath = trading/worker/Dockerfile`)
5. Networking: generate a public domain; health check path `/health`.
6. Set the minimum env vars below, then redeploy:

```bash
EXECUTION_MODE=paper
ENABLED_STRATEGIES=stage0_kalshi,stage0_okx_crypto,stage0_polymarket_us,stage0_public_rebalance
LIVE_FEEDS_ENABLED=true
ADMIN_API_TOKEN=<long-random-secret>
# Optional persistence:
# DATABASE_URL=<Railway Postgres URL>
# TRADING_JOURNAL_PATH=/data/trading/journal.jsonl
# AGENT_STATE_DIR=/data/agent-state   # or AGENT_STATE_REPO=jonnyterrero/agent-state + GITHUB_TOKEN
```

7. Open the public URL → `/` dashboard should show **Live feeds: ON**, watchlist symbols,
   and overlap % once the first loop completes. JSON: `/portfolio`, `/journal`, `/status`.

Local paper smoke (no keys — simulated quotes unless live feeds on):

```bash
cd trading/worker
pip install -e ../core -e ../adapters -e ".[dev]"
export EXECUTION_MODE=paper
export ENABLED_STRATEGIES=stage0_kalshi,stage0_okx_crypto,stage0_polymarket_us,stage0_public_rebalance
export DATABASE_URL=sqlite+aiosqlite:///./data/trading_core.db
export LIVE_FEEDS_ENABLED=true
export TRADING_JOURNAL_PATH=./data/journal.jsonl
python -m trading_worker.runner
```

Open `http://localhost:8080/` for the mobile-friendly dashboard (venues, live-feed health,
agent-state portfolio/overlap, journal).

## Environment variables

| Variable | Required | Notes |
|----------|----------|-------|
| `EXECUTION_MODE` | yes | `paper` (default) or `demo` — avoid `live` until Stage 1 |
| `ENABLED_STRATEGIES` | recommended | e.g. `stage0_kalshi,stage0_okx_crypto,stage0_polymarket_us,stage0_public_rebalance` |
| `DATABASE_URL` | yes (prod) | Railway Postgres URL is fine (`postgres://` or `postgresql://`); normalized to `postgresql+asyncpg://` |
| `ADMIN_API_TOKEN` | **required on Railway** | Bearer token for `POST /admin/reset-kill-switch` |
| `ALERT_WEBHOOK_URL` | optional | Slack/Discord/generic webhook for kill-switch / graduation / adapter errors |
| `LIVE_ENABLED` | no | default `false` |
| `LIVE_FEEDS_ENABLED` | no | default `false`; set `true` for public read-only live quotes on paper fills |
| `AGENT_STATE_DIR` | no | Local checkout of `jonnyterrero/agent-state` (watchlist/holdings/policy) |
| `AGENT_STATE_REPO` | no | e.g. `jonnyterrero/agent-state` for read-only GitHub fetch when dir unset |
| `GITHUB_TOKEN` | no | Optional PAT for private/rate-limited agent-state fetch |
| `TRADING_JOURNAL_PATH` | no | Append-only `trd-YYYY-MM-DD-NNN` JSONL path; in-memory if unset |
| `POLYGON_API_KEY` | no | Optional equity quotes; Stooq/Yahoo used when unset |
| `OKX_ALLOW_LIVE` | no | default `false`; demo uses `OKX_SIMULATED=1` |
| `KALSHI_ALLOW_PRODUCTION` | no | default `false` |
| `POLYMARKET_US_ALLOW_LIVE` | no | default `false` |
| `PUBLIC_ALLOW_LIVE` | no | default `false` |
| `PORT` | auto | Railway injects this; worker reads it |
| `POLICY_PATH` | auto | Dockerfile sets `/app/config/public-sleeve-policy.yaml` |

### Live public feeds (Phase 4)

When `LIVE_FEEDS_ENABLED=true`, the paper adapter prices fills from:

- **Crypto:** OKX public ticker → Coinbase public ticker fallback (`BTC`, `ETH`, `SOL`, `UNI`, `ADA`)
- **Equities/ETFs:** Polygon (if `POLYGON_API_KEY`) → Stooq → Yahoo (`VOO`, `VXUS`, `QQQM`, `SMH`, `NLR`, `GLD`, `IBIT`, `SGOV`, …)
- **Kalshi:** public REST markets/orderbook (read-only)
- **Polymarket:** Gamma API `https://gamma-api.polymarket.com/markets` (read-only odds — never order submission)

A single feed timeout falls back to the last cached / simulated quote. Fees & slippage still apply on paper fills.

### agent-state conventions

- `null` policy limits mean **untested**, never unlimited — the loader applies safe Stage 0 defaults.
- Empty/`null` holdings `as_of` is reported as **stale** on `/portfolio` and the dashboard.
- Overlap guards: combined crypto cap on `IBIT` + spot crypto; VOO/QQQM/SMH concentration warning.
- Journal records use `trd-YYYY-MM-DD-NNN` with ISO-8601 timestamps that include a UTC offset.

### Kalshi Demo

```
KALSHI_API_KEY_ID=...
KALSHI_PRIVATE_KEY_PEM=-----BEGIN RSA PRIVATE KEY-----\n...\n-----END RSA PRIVATE KEY-----
KALSHI_BASE_URL=https://demo-api.kalshi.co/trade-api/v2
KALSHI_ALLOW_PRODUCTION=false
```

### OKX US Demo

```
OKX_API_KEY=...
OKX_SECRET_KEY=...
OKX_PASSPHRASE=...
OKX_BASE_URL=https://www.okx.com
OKX_SIMULATED=1
OKX_ALLOW_LIVE=false
```

Trade-only: the adapter never calls withdrawal/transfer endpoints. Keep withdrawals disabled on the OKX account.

### Polymarket US (docs.polymarket.us)

```
POLYMARKET_US_KEY_ID=...
POLYMARKET_US_SECRET_KEY=...          # base64 Ed25519 secret (shown once)
POLYMARKET_US_BASE_URL=https://api.polymarket.us
POLYMARKET_US_GATEWAY_URL=https://gateway.polymarket.us
POLYMARKET_US_ALLOW_LIVE=false
POLYMARKET_US_STAGE0_SYMBOLS=         # optional market slugs
# Optional cross-venue scanner (paper/demo only):
# POLYMARKET_US_CROSS_VENUE=true
# POLYMARKET_US_CROSS_VENUE_PAIRS=KXETHD-DEMO:PMUS-DEMO
```

US-only: the adapter refuses international CLOB hosts (`clob.polymarket.com`). Live order submission requires `POLYMARKET_US_ALLOW_LIVE=true` plus shared graduation gates.

### Public.com Trading API

```
PUBLIC_API_TOKEN=...                  # Personal Access Token secret
PUBLIC_ACCOUNT_ID=5OH85517            # tradeable brokerage (default)
PUBLIC_BASE_URL=https://api.public.com
PUBLIC_ALLOW_LIVE=false
PUBLIC_STAGE0_TARGETS=SPY:0.4,QQQ:0.3,IWM:0.15,BND:0.15
# Optional bridge inputs (JSON files mounted into the container):
# PUBLIC_BRIDGE_BATCH_PATH=/data/pilot_batch.json
# PUBLIC_INTELLIGENCE_SIGNALS_PATH=/data/intel_signals.json
```

Hard block: account `2OG64143` (high-yield) is refused per `config/public-sleeve-policy.yaml`.
Limit-only / no-options / no-shorting; protected automated-plan symbols are never sold.

## Observability

| Path | Purpose |
|------|---------|
| `/` | HTML status dashboard — venues, live feeds, portfolio/overlap, journal |
| `/health` | Liveness |
| `/status` | Mode, strategies, venues, equity, kill-switch, feed health, overlap |
| `/positions` | Open positions |
| `/intents` | Recent order intents |
| `/risk` | Kill-switch, daily PnL, drawdown, Stage 0→1 graduation per venue |
| `/portfolio` | agent-state watchlist/holdings, `as_of` staleness, crypto & tech/semi overlap % |
| `/journal` | Recent `trd-*` append-only journal records |
| `/api/cron/tick` | Vercel/GitHub: one Stage 0 tick (Bearer `CRON_SECRET` or `ADMIN_API_TOKEN`) |
| `POST /admin/kill-switch` | Trip kill switch (Bearer `ADMIN_API_TOKEN` in cloud) |
| `POST /admin/reset-kill-switch` | Reset kill switch (Bearer `ADMIN_API_TOKEN` in cloud) |

Reset kill switch (cloud requires token):

```bash
curl -X POST "$HOST/admin/reset-kill-switch" \
  -H "Authorization: Bearer $ADMIN_API_TOKEN"
```

## Safety defaults

- `EXECUTION_MODE=paper` until demo credentials are wired
- `LIVE_FEEDS_ENABLED=false` by default (tests / offline); enable explicitly for live quotes
- LIVE refused unless `LIVE_ENABLED` + graduation gates + venue live opt-in
- OKX non-demo refused unless `OKX_ALLOW_LIVE=true`
- Kalshi production hosts refused unless `KALSHI_ALLOW_PRODUCTION=true`
- Polymarket US live refused unless `POLYMARKET_US_ALLOW_LIVE=true` (and never via `clob.polymarket.com`)
- Public.com live refused unless `PUBLIC_ALLOW_LIVE=true`; account `2OG64143` always blocked
- agent-state `null` limits never treated as unlimited
- Never commit `.env` or API secrets

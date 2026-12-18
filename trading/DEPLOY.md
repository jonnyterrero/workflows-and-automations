# Deploy autonomous trading worker (Railway)

Phase 3 worker is cloud-ready for 24/7 paper/demo Stage 0 across **all four venues**:
Kalshi, OKX US, Polymarket US, and Public.com.
Build context is the **repository root** (not `trading/worker/` alone).

## Railway setup

1. New Railway project → **Empty project**.
2. Add a **PostgreSQL** plugin (optional but recommended for persistence).
3. Add a service from this GitHub repo.
4. Service settings:
   - **Root Directory**: leave empty (repo root)
   - **Dockerfile path**: `trading/worker/Dockerfile`
   - Or rely on `trading/worker/railway.toml` (`dockerfilePath = trading/worker/Dockerfile`)
5. Networking: generate a public domain; health check path `/health`.
6. Set environment variables (below). Redeploy.

Local paper smoke (no keys — all four strategies):

```bash
cd trading/worker
pip install -e ../core -e ../adapters -e ".[dev]"
export EXECUTION_MODE=paper
export ENABLED_STRATEGIES=stage0_kalshi,stage0_okx_crypto,stage0_polymarket_us,stage0_public_rebalance
export DATABASE_URL=sqlite+aiosqlite:///./data/trading_core.db
python -m trading_worker.runner
```

Open `http://localhost:8080/` for the mobile-friendly dashboard (venues + per-venue graduation).

## Environment variables

| Variable | Required | Notes |
|----------|----------|-------|
| `EXECUTION_MODE` | yes | `paper` (default) or `demo` — avoid `live` until Stage 1 |
| `ENABLED_STRATEGIES` | recommended | e.g. `stage0_kalshi,stage0_okx_crypto,stage0_polymarket_us,stage0_public_rebalance` |
| `DATABASE_URL` | yes (prod) | Railway Postgres URL is fine (`postgres://` or `postgresql://`); normalized to `postgresql+asyncpg://` |
| `ADMIN_API_TOKEN` | **required on Railway** | Bearer token for `POST /admin/reset-kill-switch` |
| `ALERT_WEBHOOK_URL` | optional | Slack/Discord/generic webhook for kill-switch / graduation / adapter errors |
| `LIVE_ENABLED` | no | default `false` |
| `OKX_ALLOW_LIVE` | no | default `false`; demo uses `OKX_SIMULATED=1` |
| `KALSHI_ALLOW_PRODUCTION` | no | default `false` |
| `POLYMARKET_US_ALLOW_LIVE` | no | default `false` |
| `PUBLIC_ALLOW_LIVE` | no | default `false` |
| `PORT` | auto | Railway injects this; worker reads it |
| `POLICY_PATH` | auto | Dockerfile sets `/app/config/public-sleeve-policy.yaml` |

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
| `/` | HTML status dashboard (phone-friendly) — 4 venues + graduation |
| `/health` | Liveness |
| `/status` | Mode, strategies, venues, equity, kill-switch, strategy errors |
| `/positions` | Open positions |
| `/intents` | Recent order intents |
| `/risk` | Kill-switch, daily PnL, drawdown, Stage 0→1 graduation per venue |

Reset kill switch (cloud requires token):

```bash
curl -X POST "$HOST/admin/reset-kill-switch" \
  -H "Authorization: Bearer $ADMIN_API_TOKEN"
```

## Safety defaults

- `EXECUTION_MODE=paper` until demo credentials are wired
- LIVE refused unless `LIVE_ENABLED` + graduation gates + venue live opt-in
- OKX non-demo refused unless `OKX_ALLOW_LIVE=true`
- Kalshi production hosts refused unless `KALSHI_ALLOW_PRODUCTION=true`
- Polymarket US live refused unless `POLYMARKET_US_ALLOW_LIVE=true` (and never via `clob.polymarket.com`)
- Public.com live refused unless `PUBLIC_ALLOW_LIVE=true`; account `2OG64143` always blocked
- Never commit `.env` or API secrets

# Deploy autonomous trading worker (Railway)

Phase 2 worker is cloud-ready for 24/7 paper/demo Stage 0 across Kalshi + OKX US.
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

Local paper smoke (no keys):

```bash
cd trading/worker
pip install -e ../core -e ../adapters -e ".[dev]"
export EXECUTION_MODE=paper
export ENABLED_STRATEGIES=stage0_kalshi,stage0_okx_crypto
export DATABASE_URL=sqlite+aiosqlite:///./data/trading_core.db
python -m trading_worker.runner
```

Open `http://localhost:8080/` for the mobile-friendly dashboard.

## Environment variables

| Variable | Required | Notes |
|----------|----------|-------|
| `EXECUTION_MODE` | yes | `paper` (default) or `demo` — avoid `live` until Stage 1 |
| `ENABLED_STRATEGIES` | recommended | e.g. `stage0_kalshi,stage0_okx_crypto` |
| `DATABASE_URL` | yes (prod) | Railway Postgres URL is fine (`postgres://` or `postgresql://`); normalized to `postgresql+asyncpg://` |
| `ADMIN_API_TOKEN` | **required on Railway** | Bearer token for `POST /admin/reset-kill-switch` |
| `ALERT_WEBHOOK_URL` | optional | Slack/Discord/generic webhook for kill-switch / graduation / adapter errors |
| `LIVE_ENABLED` | no | default `false` |
| `OKX_ALLOW_LIVE` | no | default `false`; demo uses `OKX_SIMULATED=1` |
| `KALSHI_ALLOW_PRODUCTION` | no | default `false` |
| `PORT` | auto | Railway injects this; worker reads it |
| `POLICY_PATH` | auto | Dockerfile sets `/app/config/public-sleeve-policy.yaml` |

### Kalshi Demo

```
KALSHI_API_KEY_ID=...
KALSHI_PRIVATE_KEY_PEM=-----BEGIN RSA PRIVATE KEY-----\n...\n-----END RSA PRIVATE KEY-----
KALSHI_BASE_URL=https://demo-api.kalshi.co/trade-api/v2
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

## Observability

| Path | Purpose |
|------|---------|
| `/` | HTML status dashboard (phone-friendly) |
| `/health` | Liveness |
| `/status` | Mode, strategies, equity, kill-switch, strategy errors |
| `/positions` | Open positions |
| `/intents` | Recent order intents |
| `/risk` | Kill-switch, daily PnL, drawdown, Stage 0→1 graduation |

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
- Never commit `.env` or API secrets

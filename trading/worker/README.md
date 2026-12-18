# Autonomous Trading Worker (Phase 3)

24/7 multi-venue worker: `Strategy → RiskEngine → Ledger → Adapter` in
`PAPER` or `DEMO` across Kalshi, OKX US, Polymarket US, and Public.com.

```bash
cd trading/worker
pip install -e ../core -e ../adapters -e ".[dev]"
export EXECUTION_MODE=paper
export ENABLED_STRATEGIES=stage0_kalshi,stage0_okx_crypto,stage0_polymarket_us,stage0_public_rebalance
python -m trading_worker.runner
```

| Path | Purpose |
|------|---------|
| `/` | Mobile-friendly HTML dashboard (4 venues + graduation) |
| `/health` | Liveness |
| `/status` | Mode, strategies, venues, equity, kill-switch |
| `/positions` `/intents` `/risk` | Read-only observability |
| `POST /admin/reset-kill-switch` | Bearer `ADMIN_API_TOKEN` in cloud |

Research bridges (no edits to standalone packages): `trading_worker.bridges`.

Full Railway steps: [`../DEPLOY.md`](../DEPLOY.md).

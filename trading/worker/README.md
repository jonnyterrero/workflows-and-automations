# Autonomous Trading Worker (Phase 2)

24/7 multi-venue worker: `Strategy → RiskEngine → Ledger → Adapter` in
`PAPER` or `DEMO` across Kalshi + OKX US Stage 0 strategies.

```bash
cd trading/worker
pip install -e ../core -e ../adapters -e ".[dev]"
export EXECUTION_MODE=paper
export ENABLED_STRATEGIES=stage0_kalshi,stage0_okx_crypto
python -m trading_worker.runner
```

| Path | Purpose |
|------|---------|
| `/` | Mobile-friendly HTML dashboard |
| `/health` | Liveness |
| `/status` | Mode, strategies, equity, kill-switch |
| `/positions` `/intents` `/risk` | Read-only observability |
| `POST /admin/reset-kill-switch` | Bearer `ADMIN_API_TOKEN` in cloud |

Research bridges (no edits to standalone packages): `trading_worker.bridges`.

Full Railway steps: [`../DEPLOY.md`](../DEPLOY.md).

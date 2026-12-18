# Autonomous Trading Worker

24/7 async worker that runs `Strategy -> RiskEngine -> Ledger -> Adapter` in
`PAPER` or Kalshi `DEMO` mode.

```bash
cd trading/worker
pip install -e ../core -e ../adapters -e .
python -m trading_worker.runner
```

Health: `GET /health` · Status: `GET /status` · Kill-switch reset: `POST /admin/reset-kill-switch`

See `trading/core/README.md` for architecture and Railway deploy notes.

# Trading Venue Adapters

Async adapters implementing `VenueAdapter` for Stage 0 paper/demo validation and later live venues.

| Adapter | Status | Notes |
|---------|--------|-------|
| `PaperAdapter` | Working | Simulated equities, crypto, binary events |
| `KalshiAdapter` | Working | Defaults to Kalshi **Demo** API; RSA-PSS signing |
| `OKXUSAdapter` | Working | OKX v5 REST; demo via `x-simulated-trading: 1`; trade-only |
| `PolymarketUSAdapter` | Stub | Use `docs.polymarket.us` (not international CLOB) |
| `PublicAdapter` | Stub | Public.com Trading API |

## OKX US (Phase 2)

```bash
export OKX_API_KEY=...
export OKX_SECRET_KEY=...
export OKX_PASSPHRASE=...
export OKX_SIMULATED=1          # default — sends x-simulated-trading: 1
export OKX_ALLOW_LIVE=false     # required true for non-demo
```

HMAC-SHA256 signs `{timestamp}{METHOD}{requestPath}{body}`. Withdrawal/transfer
paths are refused by the adapter.

## Env contracts

See each adapter module docstring and `.env.example` in `trading/worker/`.

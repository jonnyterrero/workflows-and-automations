# Trading Venue Adapters

Async adapters implementing `VenueAdapter` for Stage 0 paper/demo validation and later live venues.

| Adapter | Status | Notes |
|---------|--------|-------|
| `PaperAdapter` | Working | Simulated equities, crypto, binary events |
| `KalshiAdapter` | Working | Defaults to Kalshi **Demo** API; RSA-PSS signing |
| `OKXUSAdapter` | Stub | Florida US: OKX US v5 demo, withdrawals disabled |
| `PolymarketUSAdapter` | Stub | Use `docs.polymarket.us` (not international CLOB) |
| `PublicAdapter` | Stub | Public.com Trading API |

## Env contracts

See each adapter module docstring and `.env.example` in `trading/worker/`.

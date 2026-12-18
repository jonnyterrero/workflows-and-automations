# Trading Venue Adapters

Async adapters implementing `VenueAdapter` for Stage 0 paper/demo validation and later live venues.

| Adapter | Status | Notes |
|---------|--------|-------|
| `PaperAdapter` | Working | Simulated equities, crypto, binary events |
| `KalshiAdapter` | Working | Defaults to Kalshi **Demo** API; RSA-PSS signing |
| `OKXUSAdapter` | Working | OKX v5 REST; demo via `x-simulated-trading: 1`; trade-only |
| `PolymarketUSAdapter` | Working | docs.polymarket.us; Ed25519; refuses international CLOB |
| `PublicAdapter` | Working | Public.com Trading API; blocks `2OG64143`; protected sells |

## Polymarket US (Phase 3)

```bash
export POLYMARKET_US_KEY_ID=...
export POLYMARKET_US_SECRET_KEY=...   # base64 Ed25519
export POLYMARKET_US_BASE_URL=https://api.polymarket.us
export POLYMARKET_US_GATEWAY_URL=https://gateway.polymarket.us
export POLYMARKET_US_ALLOW_LIVE=false
```

Ed25519 signs `{timestamp}{METHOD}{path}`. International `clob.polymarket.com`
hosts are refused. Live submission requires `POLYMARKET_US_ALLOW_LIVE=true`.

## Public.com (Phase 3)

```bash
export PUBLIC_API_TOKEN=...
export PUBLIC_ACCOUNT_ID=5OH85517     # default tradeable brokerage
export PUBLIC_BASE_URL=https://api.public.com
export PUBLIC_ALLOW_LIVE=false
```

Secret → bearer access token. Account `2OG64143` is hard-blocked. Limit-only,
no options, no shorting; automated-plan symbols from
`config/public-sleeve-policy.yaml` cannot be sold.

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

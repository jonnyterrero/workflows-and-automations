# Commander API — Polybot trading bot control plane

Authenticated HTTP controls so the main trading bot (and the dashboard) can
operate Stage 0 **paper** mode. All write routes require:

```http
Authorization: Bearer <ADMIN_API_TOKEN>
```

Unauthenticated or bad tokens return **401**. Missing token in cloud mode
returns **403** on admin routes.

Hard refusals (always **403**, never executed):

- Enabling live trading (`live_enabled`, venue `*_allow_live`, `execution_mode=live`)
- Adding funds / deposits
- Raising risk limits (`max_position_pct_equity`, `stage1_max_order_usd`, …)

---

## Read (public unless noted)

| Method | Path | Notes |
|--------|------|-------|
| `GET` | `/` | HTML command-center dashboard |
| `GET` | `/status` | Mode, equity, cash, PnL, drawdown, kill switch, feed health, agent/runtime state |
| `GET` | `/positions` | Open positions |
| `GET` | `/intents?limit=20` | Recent orders (includes rationale) |
| `GET` | `/intel` | Kalshi + Polymarket snapshots / movers / signals |
| `GET` | `/trade-helper` | Decision-support setups (never places orders) |
| `GET` | `/readiness` | Graduation gates per strategy |
| `GET` | `/equity?limit=100` | Equity curve points from ledger snapshots |
| `GET` | `/risk` | Risk + graduation progress |
| `GET` | `/portfolio` | Agent-state holdings / overlap / live feeds |
| `GET` | `/journal` | Recent journal records |

---

## Admin / Commander (Bearer required)

### Consolidated snapshot

```http
GET /admin/commander
Authorization: Bearer <ADMIN_API_TOKEN>
```

Returns one JSON object: `status`, `positions`, `orders`, `intel`,
`trade_helper`, `readiness`, `equity`, `feed_health`, `audit`.

### Audit log

```http
GET /admin/audit?limit=50
Authorization: Bearer <ADMIN_API_TOKEN>
```

### Run a paper tick now

```http
POST /admin/tick
Authorization: Bearer <ADMIN_API_TOKEN>
Content-Type: application/json

{"reason":"bot_requested_tick"}
```

### Engage kill switch

```http
POST /admin/kill-switch
Authorization: Bearer <ADMIN_API_TOKEN>
Content-Type: application/json

{"reason":"operator_pause"}
```

### Release kill switch

```http
POST /admin/reset-kill-switch
Authorization: Bearer <ADMIN_API_TOKEN>
Content-Type: application/json

{"reason":"resume_paper"}
```

### Pause / resume a strategy

```http
POST /admin/strategies/pause
Authorization: Bearer <ADMIN_API_TOKEN>
Content-Type: application/json

{"strategy_id":"stage0_kalshi","reason":"investigate sizing"}
```

```http
POST /admin/strategies/resume
Authorization: Bearer <ADMIN_API_TOKEN>
Content-Type: application/json

{"strategy_id":"stage0_kalshi","reason":"cleared"}
```

### Platform mode

`autonomous` | `trade_helper` | `dual`

```http
POST /admin/platform-mode
Authorization: Bearer <ADMIN_API_TOKEN>
Content-Type: application/json

{"mode":"dual","reason":"default ops"}
```

### Retire leftover demo positions (paper only)

Zeros `*-DEMO` open positions (e.g. `KXETHD-DEMO`, `PMUS-DEMO`). Does **not**
delete fill/order history. Idempotent when none remain.

```http
POST /admin/retire-demo-positions
Authorization: Bearer <ADMIN_API_TOKEN>
Content-Type: application/json

{"reason":"cleanup leftover demo fills"}
```

---

## Cron tick (existing)

`GET|POST /api/cron/tick` accepts Bearer `CRON_SECRET` **or** `ADMIN_API_TOKEN`.
Same paper Stage 0 tick used by Vercel Hobby cron / GitHub Actions.

---

## Notes for the trading bot

1. Prefer `GET /admin/commander` for a single refresh, then issue one write at a time.
2. Always send a `reason` string — it is persisted in `admin_audit_log` (Neon).
3. Dashboard stores the token in `localStorage` for operator convenience; the bot
   should keep `ADMIN_API_TOKEN` in its own secret store.

"""Optional webhook notifier for circuit breakers, graduation, and adapter errors."""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime
from typing import Any

import httpx

logger = logging.getLogger("trading_worker.alerts")


class AlertNotifier:
    """Posts concise JSON alerts to ALERT_WEBHOOK_URL when configured."""

    def __init__(
        self,
        webhook_url: str | None = None,
        *,
        client: httpx.AsyncClient | None = None,
        enabled: bool | None = None,
    ) -> None:
        self.webhook_url = (webhook_url or os.getenv("ALERT_WEBHOOK_URL") or "").strip() or None
        self._owns_client = client is None
        self._client = client
        if enabled is None:
            enabled = self.webhook_url is not None
        self.enabled = bool(enabled and self.webhook_url)

    async def _ensure_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=10.0)
            self._owns_client = True
        return self._client

    async def aclose(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    async def send(
        self,
        event: str,
        message: str,
        *,
        severity: str = "warning",
        **fields: Any,
    ) -> bool:
        if not self.enabled or not self.webhook_url:
            return False
        payload = {
            "event": event,
            "message": message,
            "severity": severity,
            "ts": datetime.now(UTC).isoformat(),
            **{k: _stringify(v) for k, v in fields.items()},
        }
        try:
            client = await self._ensure_client()
            response = await client.post(self.webhook_url, json=payload)
            if response.status_code >= 400:
                logger.warning(
                    "alert webhook failed status=%s body=%s",
                    response.status_code,
                    response.text[:200],
                )
                return False
            return True
        except Exception:
            logger.exception("alert webhook error event=%s", event)
            return False

    async def circuit_breaker(self, reason: str, **fields: Any) -> bool:
        return await self.send(
            "circuit_breaker",
            f"Kill switch tripped: {reason}",
            severity="critical",
            reason=reason,
            **fields,
        )

    async def graduation(self, strategy_id: str, **fields: Any) -> bool:
        return await self.send(
            "stage0_graduation",
            f"Strategy {strategy_id} met Stage 0 → Stage 1 graduation criteria",
            severity="info",
            strategy_id=strategy_id,
            **fields,
        )

    async def adapter_errors(self, venue: str, streak: int, **fields: Any) -> bool:
        return await self.send(
            "adapter_errors",
            f"Adapter {venue} hit repeated errors (streak={streak})",
            severity="error",
            venue=venue,
            streak=streak,
            **fields,
        )


def _stringify(value: Any) -> Any:
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)

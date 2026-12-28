"""Applies stored webhook events, retrying failures with growing delays."""

import asyncio
import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker

from conduit.config import Settings
from conduit.errors import OperationInProgress
from conduit.models import DeadLetterEvent, WebhookEvent, utcnow
from conduit.telemetry import WEBHOOKS
from conduit.webhooks.events import apply_event

log = logging.getLogger("conduit.webhooks")


class WebhookWorker:
    def __init__(
        self,
        sessionmaker: async_sessionmaker,
        settings: Settings,
        wakeup: asyncio.Event | None = None,
    ):
        self.sessionmaker = sessionmaker
        self.settings = settings
        self.wakeup = wakeup or asyncio.Event()

    def backoff(self, attempts: int) -> timedelta:
        """2s, 4s, 8s ... capped. `attempts` counts failures so far (1 after the first)."""
        s = self.settings
        return timedelta(
            seconds=min(
                s.webhook_backoff_base_seconds * 2 ** (attempts - 1), s.webhook_backoff_cap_seconds
            )
        )

    async def process_pending(self, limit: int = 50, now: datetime | None = None) -> int:
        """Handle every event that is due. Returns how many were handled (any outcome)."""
        now = now or utcnow()
        async with self.sessionmaker() as session:
            ids = (
                (
                    await session.execute(
                        select(WebhookEvent.id)
                        .where(
                            WebhookEvent.status == "pending", WebhookEvent.next_attempt_at <= now
                        )
                        .order_by(WebhookEvent.id)
                        .limit(limit)
                    )
                )
                .scalars()
                .all()
            )
        handled = 0
        for event_id in ids:
            handled += await self._process_one(event_id, now)
        return handled

    async def _process_one(self, event_id: int, now: datetime) -> int:
        error: str | None = None
        waiting = False  # our own provider call is running: not a failure
        async with self.sessionmaker() as session:
            # SKIP LOCKED: if another worker has this row, leave it to them.
            row = (
                await session.execute(
                    select(WebhookEvent)
                    .where(WebhookEvent.id == event_id, WebhookEvent.status == "pending")
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if row is None:
                return 0
            try:
                outcome, note = await apply_event(
                    session,
                    row.provider,
                    row.event_type,
                    row.payload,
                    fee_bps=self.settings.fee_basis_points,
                    operation_timeout=self.settings.provider_operation_timeout_seconds,
                )
                row.status, row.note, row.processed_at = outcome, note[:255], now
                row.attempts += 1
                row.last_error = None
                await session.commit()
                WEBHOOKS.labels(row.provider, outcome).inc()
                return 1
            except Exception as exc:
                await session.rollback()
                error = f"{type(exc).__name__}: {exc}"[:500]
                waiting = isinstance(exc, OperationInProgress)

        async with self.sessionmaker() as session:
            row = (
                await session.execute(
                    select(WebhookEvent).where(WebhookEvent.id == event_id).with_for_update()
                )
            ).scalar_one()
            if not waiting:  # the mark times out, so this cannot go on for ever
                row.attempts += 1
            row.last_error = error
            if row.attempts >= self.settings.webhook_max_attempts:
                row.status = "dead"
                session.add(
                    DeadLetterEvent(
                        webhook_event_id=row.id,
                        provider=row.provider,
                        event_id=row.event_id,
                        payload=row.payload,
                        error=error,
                    )
                )
                log.error(
                    "webhook %s/%s moved to dead letter: %s", row.provider, row.event_id, error
                )
            else:
                row.next_attempt_at = now + self.backoff(max(row.attempts, 1))
            await session.commit()
            WEBHOOKS.labels(row.provider, "dead" if row.status == "dead" else "retry").inc()
        return 1

    async def run_forever(self) -> None:
        while True:
            try:
                handled = await self.process_pending()
            except Exception:
                log.exception("webhook worker pass failed")
                handled = 0
            if handled:
                continue
            try:
                await asyncio.wait_for(self.wakeup.wait(), self.settings.webhook_poll_seconds)
            except TimeoutError:
                pass
            self.wakeup.clear()

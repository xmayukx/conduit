"""Transactional outbox: save the message with the change, send it afterwards.

`enqueue` runs inside the same database transaction as the payment change, so the two
either both happen or neither does. `OutboxPublisher` later copies saved messages to a Redis
stream. Delivery is at-least-once: if the process dies after sending but before marking a
row, it is sent again. Each stream entry carries the outbox `id` so a reader can skip repeats.
"""

import asyncio
import json
import logging

from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from conduit.config import Settings
from conduit.models import OutboxEvent, Payment, utcnow
from conduit.state_machine import Status

log = logging.getLogger("conduit.outbox")

EVENT_FOR_STATUS = {
    Status.AUTHORIZED: "payment.authorized",
    Status.CAPTURED: "payment.captured",
    Status.FAILED: "payment.failed",
    Status.CANCELED: "payment.canceled",
    Status.PARTIALLY_REFUNDED: "payment.partially_refunded",
    Status.REFUNDED: "payment.refunded",
}


async def enqueue(
    session: AsyncSession,
    payment: Payment,
    target: Status,
    previous: str,
    refund_amount: int | None = None,
) -> None:
    payload = {
        "payment_id": payment.id,
        "status": target.value,
        "previous_status": previous,
        "amount": payment.amount,
        "currency": payment.currency,
        "provider": payment.provider,
        "refunded_amount": payment.refunded_amount,
    }
    if refund_amount is not None:
        payload["refund_amount"] = refund_amount
    session.add(
        OutboxEvent(payment_id=payment.id, event_type=EVENT_FOR_STATUS[target], payload=payload)
    )
    await session.flush()


class OutboxPublisher:
    def __init__(self, sessionmaker: async_sessionmaker, redis: Redis, settings: Settings):
        self.sessionmaker = sessionmaker
        self.redis = redis
        self.settings = settings

    async def publish_pending(self, limit: int | None = None) -> int:
        """Send unsent messages in order. Returns how many were sent."""
        limit = limit or self.settings.outbox_batch_size
        sent = 0
        async with self.sessionmaker() as session:
            # SKIP LOCKED: two publishers never take the same row.
            rows = (
                (
                    await session.execute(
                        select(OutboxEvent)
                        .where(OutboxEvent.published_at.is_(None))
                        .order_by(OutboxEvent.id)
                        .limit(limit)
                        .with_for_update(skip_locked=True)
                    )
                )
                .scalars()
                .all()
            )
            for row in rows:
                try:
                    await self.redis.xadd(
                        self.settings.outbox_stream,
                        {
                            "id": str(row.id),
                            "type": row.event_type,
                            "payment_id": row.payment_id,
                            "payload": json.dumps(row.payload),
                        },
                        maxlen=100_000,
                        approximate=True,
                    )
                except Exception as exc:
                    # Keep order: stop here and try again on the next pass.
                    row.attempts += 1
                    row.last_error = f"{type(exc).__name__}: {exc}"[:500]
                    break
                row.published_at = utcnow()
                row.attempts += 1
                row.last_error = None
                sent += 1
            await session.commit()
        return sent

    async def run_forever(self) -> None:
        while True:
            try:
                sent = await self.publish_pending()
            except Exception:
                log.exception("outbox publish pass failed")
                sent = 0
            if not sent:
                await asyncio.sleep(self.settings.outbox_poll_seconds)

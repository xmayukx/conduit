"""Close payments that wait for a customer who never came.

A Razorpay payment starts as an order and stays `created` until the customer pays. If they
never do, nothing ever tells us, so it would sit there forever. This sweep asks the provider
and closes such a payment as canceled, but only when the provider says plainly that nothing
was paid. If anything was paid, or the provider cannot say, the payment is left alone:
reconciliation reports a payment that was paid without our knowing.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from conduit.config import Settings
from conduit.models import Payment, PaymentEvent, utcnow
from conduit.providers.base import PaymentProvider
from conduit.services.payments import PaymentService
from conduit.state_machine import Status

log = logging.getLogger("conduit.expiry")

PAID_NOTE = "paid at the provider, but no webhook arrived; left for reconciliation"


@dataclass(frozen=True)
class SweepResult:
    expired: int = 0
    paid: int = 0  # paid at the provider: not touched, noted once
    unknown: int = 0  # the provider could not say: not touched


class ExpirySweeper:
    def __init__(
        self,
        sessionmaker: async_sessionmaker,
        providers: dict[str, PaymentProvider],
        settings: Settings,
        *,
        clock: Callable[[], datetime] = utcnow,
    ):
        self.sessionmaker = sessionmaker
        self.providers = providers
        self.settings = settings
        self.clock = clock

    async def sweep(self) -> SweepResult:
        s = self.settings
        cutoff = self.clock() - timedelta(minutes=s.payment_expiry_minutes)
        async with self.sessionmaker() as session:
            noted = exists().where(
                PaymentEvent.payment_id == Payment.id, PaymentEvent.detail == PAID_NOTE
            )
            candidates = (
                await session.execute(
                    select(Payment.id, Payment.provider, Payment.provider_ref)
                    .where(
                        Payment.status == Status.CREATED.value,
                        Payment.provider_ref.is_not(None),
                        Payment.created_at <= cutoff,
                        ~noted,
                    )
                    .order_by(Payment.created_at)
                    .limit(s.expiry_batch_size)
                )
            ).all()

        expired = paid = unknown = 0
        for payment_id, provider_name, reference in candidates:
            provider = self.providers.get(provider_name or "")
            try:
                state = await provider.payment_state(reference=reference) if provider else "unknown"
            except Exception:  # a broken provider must not stop the others being swept
                log.exception("payment_state failed for %s", payment_id)
                state = "unknown"
            if state == "unpaid":
                expired += await self._expire(payment_id, reference)
            elif state == "paid":
                paid += await self._note_paid(payment_id, reference, provider_name)
            else:
                unknown += 1
        return SweepResult(expired, paid, unknown)

    async def _expire(self, payment_id: str, reference: str) -> int:
        minutes = self.settings.payment_expiry_minutes
        async with self.sessionmaker() as session:
            service = PaymentService(session, {}, "mock", fee_bps=self.settings.fee_basis_points)
            payment = await service.get_locked(payment_id)
            # The customer may have paid, or the webhook may have landed, since we asked.
            if payment.status != Status.CREATED.value or payment.provider_ref != reference:
                return 0
            await service.transition(
                payment, Status.CANCELED, f"expired: not paid within {minutes} minutes"
            )
            await session.commit()
        return 1

    async def _note_paid(self, payment_id: str, reference: str, provider_name: str | None) -> int:
        async with self.sessionmaker() as session:
            service = PaymentService(session, {}, "mock", fee_bps=self.settings.fee_basis_points)
            payment = await service.get_locked(payment_id)
            if payment.status != Status.CREATED.value or payment.provider_ref != reference:
                return 0
            await service.transition_note(payment, PAID_NOTE)
            await session.commit()
        log.warning("payment %s is paid at %s but still created here", payment_id, provider_name)
        return 1

    async def run_forever(self) -> None:
        while True:
            try:
                result = await self.sweep()
                if result.expired:
                    log.info("expired %d unpaid payments", result.expired)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("expiry sweep failed")
            await asyncio.sleep(self.settings.expiry_poll_seconds)

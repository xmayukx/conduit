from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conduit.errors import InvalidAmount, PaymentNotFound, ProviderError
from conduit.models import Payment, PaymentEvent
from conduit.providers.base import PaymentProvider
from conduit.state_machine import Status, assert_transition


class PaymentService:
    """All payment rules live here. The caller owns the transaction (commit/rollback)."""

    def __init__(self, session: AsyncSession, provider: PaymentProvider):
        self.session = session
        self.provider = provider

    async def _get_locked(self, payment_id: str) -> Payment:
        # FOR UPDATE: two requests changing one payment queue up instead of racing.
        # (SQLite ignores it; Postgres honours it.)
        stmt = select(Payment).where(Payment.id == payment_id).with_for_update()
        payment = (await self.session.execute(stmt)).scalar_one_or_none()
        if payment is None:
            raise PaymentNotFound(payment_id)
        return payment

    async def _move(self, payment: Payment, target: Status, detail: str | None = None) -> None:
        assert_transition(payment.status, target)
        self.session.add(
            PaymentEvent(
                payment_id=payment.id,
                from_status=payment.status,
                to_status=target.value,
                detail=detail,
            )
        )
        payment.status = target.value
        await self.session.flush()

    async def get(self, payment_id: str) -> tuple[Payment, list[PaymentEvent]]:
        payment = (
            await self.session.execute(select(Payment).where(Payment.id == payment_id))
        ).scalar_one_or_none()
        if payment is None:
            raise PaymentNotFound(payment_id)
        events = (
            (
                await self.session.execute(
                    select(PaymentEvent)
                    .where(PaymentEvent.payment_id == payment_id)
                    .order_by(PaymentEvent.id)
                )
            )
            .scalars()
            .all()
        )
        return payment, list(events)

    async def create(self, *, amount: int, currency: str, description: str | None) -> Payment:
        payment = Payment(amount=amount, currency=currency, description=description)
        self.session.add(payment)
        await self.session.flush()
        self.session.add(
            PaymentEvent(payment_id=payment.id, from_status=None, to_status=Status.CREATED.value)
        )
        result = await self.provider.authorize(
            payment_id=payment.id, amount=amount, currency=currency
        )
        payment.provider = self.provider.name
        if result.ok:
            payment.provider_ref = result.reference
            await self._move(payment, Status.AUTHORIZED, "authorized by provider")
        else:
            await self._move(payment, Status.FAILED, result.error_code)
        return payment

    async def capture(self, payment_id: str) -> Payment:
        payment = await self._get_locked(payment_id)
        assert_transition(payment.status, Status.CAPTURED)  # reject before any provider call
        result = await self.provider.capture(
            payment_id=payment.id, reference=payment.provider_ref, amount=payment.amount
        )
        if result.ok:
            await self._move(payment, Status.CAPTURED)
        else:
            await self._move(payment, Status.FAILED, result.error_code)
        return payment

    async def cancel(self, payment_id: str) -> Payment:
        payment = await self._get_locked(payment_id)
        assert_transition(payment.status, Status.CANCELED)
        if payment.status == Status.AUTHORIZED:
            await self.provider.cancel(payment_id=payment.id, reference=payment.provider_ref)
        await self._move(payment, Status.CANCELED)
        return payment

    async def refund(self, payment_id: str, amount: int | None = None) -> Payment:
        payment = await self._get_locked(payment_id)
        remaining = payment.amount - payment.refunded_amount
        amount = remaining if amount is None else amount
        target = Status.REFUNDED if amount == remaining else Status.PARTIALLY_REFUNDED
        assert_transition(payment.status, target)  # a refund before capture stops here
        if amount > remaining:
            raise InvalidAmount(f"Only {remaining} left to refund")
        result = await self.provider.refund(
            payment_id=payment.id, reference=payment.provider_ref, amount=amount
        )
        if not result.ok:
            raise ProviderError(f"Provider refused the refund: {result.error_code}")
        payment.refunded_amount += amount
        await self._move(payment, target, f"refunded {amount}")
        return payment

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conduit import ledger, outbox
from conduit.errors import InvalidAmount, PaymentNotFound, ProviderError, UnknownProvider
from conduit.models import Payment, PaymentEvent
from conduit.providers.base import PaymentProvider
from conduit.state_machine import Status, assert_transition


class PaymentService:
    """All payment rules live here. The caller owns the transaction (commit/rollback)."""

    def __init__(
        self,
        session: AsyncSession,
        providers: dict[str, PaymentProvider],
        default: str = "mock",
        *,
        fee_bps: int,
    ):
        self.session = session
        self.providers = providers
        self.default = default
        self.fee_bps = fee_bps

    def _provider(self, name: str | None) -> PaymentProvider:
        try:
            return self.providers[name or self.default]
        except KeyError:
            raise UnknownProvider(f"Provider '{name or self.default}' is not configured") from None

    async def get_locked(self, payment_id: str) -> Payment:
        # FOR UPDATE: two requests changing one payment queue up instead of racing.
        # (SQLite ignores it; Postgres honours it.)
        stmt = select(Payment).where(Payment.id == payment_id).with_for_update()
        payment = (await self.session.execute(stmt)).scalar_one_or_none()
        if payment is None:
            raise PaymentNotFound(payment_id)
        return payment

    async def transition(
        self,
        payment: Payment,
        target: Status,
        detail: str | None = None,
        *,
        refund_amount: int | None = None,
    ) -> None:
        """The one place a status changes. Also writes the money lines and the outbox message.

        A refund target needs `refund_amount` (this refund only), and the caller must already
        have added it to `payment.refunded_amount`.
        """
        assert_transition(payment.status, target)
        previous = payment.status
        self.session.add(
            PaymentEvent(
                payment_id=payment.id,
                from_status=previous,
                to_status=target.value,
                detail=detail,
            )
        )
        payment.status = target.value
        await self.session.flush()
        await self._post_money(payment, target, refund_amount)
        await outbox.enqueue(self.session, payment, target, previous, refund_amount)

    async def _post_money(
        self, payment: Payment, target: Status, refund_amount: int | None
    ) -> None:
        if target == Status.CAPTURED:
            lines = ledger.capture_lines(payment.amount, self.fee_bps)
            await ledger.post(self.session, payment, ledger.CAPTURE, 0, lines)
        elif target in (Status.PARTIALLY_REFUNDED, Status.REFUNDED):
            if not refund_amount or refund_amount <= 0:
                raise ledger.LedgerError("a refund transition needs a positive refund_amount")
            before = payment.refunded_amount - refund_amount
            await ledger.post(
                self.session, payment, ledger.REFUND, before, ledger.refund_lines(refund_amount)
            )

    async def transition_note(self, payment: Payment, detail: str) -> None:
        """A timeline row that records something without changing the status."""
        self.session.add(
            PaymentEvent(
                payment_id=payment.id,
                from_status=payment.status,
                to_status=payment.status,
                detail=detail,
            )
        )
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

    async def create(
        self,
        *,
        amount: int,
        currency: str,
        description: str | None,
        provider: str | None = None,
    ) -> Payment:
        provider_impl = self._provider(provider)
        payment = Payment(amount=amount, currency=currency, description=description)
        self.session.add(payment)
        await self.session.flush()
        self.session.add(
            PaymentEvent(payment_id=payment.id, from_status=None, to_status=Status.CREATED.value)
        )
        result = await provider_impl.authorize(
            payment_id=payment.id,
            amount=amount,
            currency=currency,
            idempotency_key=f"{payment.id}:authorize",
        )
        payment.provider = provider_impl.name
        if result.ok and result.pending:
            # The provider accepted it; the outcome arrives by webhook.
            payment.provider_ref = result.reference
            self.session.add(
                PaymentEvent(
                    payment_id=payment.id,
                    from_status=Status.CREATED.value,
                    to_status=Status.CREATED.value,
                    detail=f"awaiting {provider_impl.name} confirmation",
                )
            )
            await self.session.flush()
        elif result.ok:
            payment.provider_ref = result.reference
            await self.transition(payment, Status.AUTHORIZED, "authorized by provider")
        else:
            await self.transition(payment, Status.FAILED, result.error_code)
        return payment

    async def capture(self, payment_id: str) -> Payment:
        payment = await self.get_locked(payment_id)
        assert_transition(payment.status, Status.CAPTURED)  # reject before any provider call
        result = await self._provider(payment.provider).capture(
            payment_id=payment.id,
            reference=payment.provider_ref,
            amount=payment.amount,
            currency=payment.currency,
            idempotency_key=f"{payment.id}:capture",
        )
        if result.ok:
            await self.transition(payment, Status.CAPTURED)
        else:
            await self.transition(payment, Status.FAILED, result.error_code)
        return payment

    async def cancel(self, payment_id: str) -> Payment:
        payment = await self.get_locked(payment_id)
        assert_transition(payment.status, Status.CANCELED)
        if payment.status == Status.AUTHORIZED:
            result = await self._provider(payment.provider).cancel(
                payment_id=payment.id,
                reference=payment.provider_ref,
                idempotency_key=f"{payment.id}:cancel",
            )
            if not result.ok:
                raise ProviderError(f"Provider could not cancel: {result.error_code}")
        await self.transition(payment, Status.CANCELED)
        return payment

    async def refund(self, payment_id: str, amount: int | None = None) -> Payment:
        payment = await self.get_locked(payment_id)
        remaining = payment.amount - payment.refunded_amount
        amount = remaining if amount is None else amount
        target = Status.REFUNDED if amount == remaining else Status.PARTIALLY_REFUNDED
        assert_transition(payment.status, target)  # a refund before capture stops here
        if amount > remaining:
            raise InvalidAmount(f"Only {remaining} left to refund")
        result = await self._provider(payment.provider).refund(
            payment_id=payment.id,
            reference=payment.provider_ref,
            amount=amount,
            idempotency_key=f"{payment.id}:refund:{payment.refunded_amount}:{amount}",
        )
        if not result.ok:
            raise ProviderError(f"Provider refused the refund: {result.error_code}")
        payment.refunded_amount += amount
        await self.transition(payment, target, f"refunded {amount}", refund_amount=amount)
        return payment

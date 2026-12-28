import logging
import time

from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conduit import ledger, outbox
from conduit.errors import (
    InvalidAmount,
    PaymentNotFound,
    ProviderError,
    ProviderUnavailable,
    UnknownProvider,
    UnsupportedCurrency,
)
from conduit.health import Permit
from conduit.models import Payment, PaymentEvent
from conduit.providers.base import PaymentProvider, ProviderResult
from conduit.routing import Router
from conduit.state_machine import Status, assert_transition
from conduit.telemetry import FAILOVERS, STATUS_CHANGES, observe_provider_call, tracer

log = logging.getLogger("conduit.routing")


class PaymentService:
    """All payment rules live here. The caller owns the transaction (commit/rollback)."""

    def __init__(
        self,
        session: AsyncSession,
        providers: dict[str, PaymentProvider],
        default: str = "mock",
        *,
        fee_bps: int,
        router: Router | None = None,
        max_attempts: int = 3,
        slow_seconds: float = 0.0,
    ):
        self.session = session
        self.providers = providers
        self.default = default
        self.fee_bps = fee_bps
        self.router = router
        self.max_attempts = max_attempts
        self.slow_seconds = slow_seconds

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
        STATUS_CHANGES.labels(target.value).inc()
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

    async def _chain(self, currency: str, pinned: str | None) -> list[str]:
        """The providers to try, best first. A provider named in the request is the only one."""
        if pinned:
            impl = self._provider(pinned)
            if currency not in impl.currencies:
                raise UnsupportedCurrency(f"{impl.name} cannot take {currency}")
            return [impl.name]
        if self.router is None:
            return [self._provider(None).name]
        try:
            names = await self.router.candidates(currency)
        except (RedisError, OSError):
            # Health data is a help, not a requirement: without it, follow the rules as written.
            log.warning("routing health unavailable, using rule order", exc_info=True)
            names = self.router.eligible(currency)
        if names:
            return names
        if self.router.eligible(currency):
            raise ProviderUnavailable(f"Every provider for {currency} is temporarily switched off")
        fallback = self.providers.get(self.default)
        if fallback is not None and currency in fallback.currencies:
            return [fallback.name]
        raise UnsupportedCurrency(f"No configured provider can take {currency}")

    async def _permit(self, name: str, pinned: bool) -> Permit:
        if pinned or self.router is None:
            return Permit(True)
        try:
            return await self.router.breaker.allow(name)
        except (RedisError, OSError):
            return Permit(True)  # fail open: never refuse payments because Redis is down

    async def _record(self, name: str, permit: Permit, result: ProviderResult, started: float):
        if self.router is None:
            return
        # A decline is a normal answer from a healthy provider. Only trouble counts against it.
        healthy = result.ok or not result.soft
        # A call that worked but took too long still holds a database connection the whole time,
        # so a slow provider is treated like a failing one: the router moves on.
        if self.slow_seconds and time.monotonic() - started > self.slow_seconds:
            healthy = False
        try:
            await self.router.breaker.record(
                name,
                permit,
                ok=healthy,
                latency_ms=round((time.monotonic() - started) * 1000),
            )
        except (RedisError, OSError):
            log.warning("could not record health for %s", name, exc_info=True)

    async def _authorize_once(
        self, impl: PaymentProvider, payment: Payment, permit: Permit
    ) -> ProviderResult:
        key = f"{payment.id}:authorize"
        started = time.monotonic()

        async def call():
            return await impl.authorize(
                payment_id=payment.id,
                amount=payment.amount,
                currency=payment.currency,
                idempotency_key=key,
            )

        with tracer.start_as_current_span("provider.authorize") as span:
            span.set_attribute("conduit.provider", impl.name)
            span.set_attribute("conduit.payment_id", payment.id)
            result = await call()
            if not result.ok and result.soft and result.ambiguous:
                # A timeout or 5xx may still have gone through. Asking again with the same key
                # makes the provider answer with what really happened, so we never guess.
                span.add_event("retry_same_key", {"error_code": result.error_code or ""})
                result = await call()
            span.set_attribute("conduit.ok", result.ok)
            if not result.ok:
                span.set_attribute("conduit.error_code", result.error_code or "")
        observe_provider_call(
            impl.name, ok=result.ok, soft=result.soft, seconds=time.monotonic() - started
        )
        await self._record(impl.name, permit, result, started)
        return result

    async def create(
        self,
        *,
        amount: int,
        currency: str,
        description: str | None,
        provider: str | None = None,
    ) -> Payment:
        chain = await self._chain(currency, provider)
        pinned = provider is not None
        payment = Payment(amount=amount, currency=currency, description=description)
        self.session.add(payment)
        await self.session.flush()
        self.session.add(
            PaymentEvent(payment_id=payment.id, from_status=None, to_status=Status.CREATED.value)
        )

        tried: list[str] = []
        result: ProviderResult | None = None
        for i, name in enumerate(chain):
            if len(tried) >= self.max_attempts:
                break
            permit = await self._permit(name, pinned)
            if not permit.allowed:
                continue
            tried.append(name)
            payment.provider = name
            result = await self._authorize_once(self.providers[name], payment, permit)
            if result.ok or not result.soft:
                break  # done, or a real "no" that another provider would not change
            if i + 1 < len(chain) and len(tried) < self.max_attempts:
                await self.transition_note(
                    payment, f"{name} unavailable ({result.error_code}); trying the next provider"
                )

        if result is None:
            raise ProviderUnavailable(f"Every provider for {currency} is temporarily switched off")

        name = tried[-1]
        if result.ok and result.pending:
            # The provider accepted it; the outcome arrives by webhook.
            payment.provider_ref = result.reference
            self.session.add(
                PaymentEvent(
                    payment_id=payment.id,
                    from_status=Status.CREATED.value,
                    to_status=Status.CREATED.value,
                    detail=f"awaiting {name} confirmation",
                )
            )
            await self.session.flush()
        elif result.ok:
            payment.provider_ref = result.reference
            detail = "authorized by provider"
            if len(tried) > 1:
                detail = f"authorized by {name} after {tried[0]} failed"
                FAILOVERS.labels(tried[0], name).inc()
            await self.transition(payment, Status.AUTHORIZED, detail)
        else:
            detail = result.error_code
            if len(tried) > 1:
                detail = f"{result.error_code} (tried {', '.join(tried)})"
            await self.transition(payment, Status.FAILED, detail)
        return payment

    async def capture(self, payment_id: str) -> Payment:
        payment = await self.get_locked(payment_id)
        assert_transition(payment.status, Status.CAPTURED)  # reject before any provider call
        impl = self._provider(payment.provider)

        async def call():
            return await impl.capture(
                payment_id=payment.id,
                reference=payment.provider_ref,
                amount=payment.amount,
                currency=payment.currency,
                idempotency_key=f"{payment.id}:capture",
            )

        result = await call()
        if not result.ok and result.soft and result.ambiguous:
            result = await call()
        if result.ok:
            await self.transition(payment, Status.CAPTURED)
            return payment

        # An error does not prove the money stayed put: a repeat of a capture that worked is
        # refused, and a request still running answers with a conflict. Ask where it is.
        state = await impl.capture_state(reference=payment.provider_ref)
        if state == "captured":
            await self.transition(payment, Status.CAPTURED, "capture confirmed by the provider")
        elif state == "released":
            await self.transition(payment, Status.FAILED, result.error_code)
        else:
            # "failed" is final, so it needs the provider to say the hold is gone.
            log.warning(
                "capture of %s not confirmed: %s (money %s)", payment.id, result.error_code, state
            )
            outcome = "did not go through" if state == "held" else "is not confirmed, retry it"
            raise ProviderError(
                f"Capture {outcome} ({result.error_code}); the payment is still authorized"
            )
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

import logging
import secrets
import time
from contextlib import asynccontextmanager
from datetime import UTC, timedelta

from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from conduit import ledger, outbox
from conduit.errors import (
    IdempotencyMismatch,
    InvalidAmount,
    OperationInProgress,
    PaymentNotFound,
    ProviderError,
    ProviderUnavailable,
    UnknownProvider,
    UnsupportedCurrency,
)
from conduit.health import Permit
from conduit.models import Payment, PaymentEvent, utcnow
from conduit.providers.base import PaymentProvider, ProviderResult
from conduit.routing import Router
from conduit.state_machine import Status, assert_transition
from conduit.telemetry import FAILOVERS, STATUS_CHANGES, observe_provider_call, tracer

log = logging.getLogger("conduit.routing")


class PaymentService:
    """All payment rules live here. The caller commits the final result.

    Create, capture and cancel commit first and call the provider with no transaction open, so
    a slow provider holds no database connection and no row lock. `in_flight` stands in for the
    lock. Refunds still call inside the transaction, holding the row lock: moving them needs a
    record of each refund, so that a lost reply can be matched to the right one.
    `in_flight` reads "operation:token". With `in_flight_at` set the call is running; with it empty
    the outcome is unknown and has to be settled with the provider before anything follows.
    """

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
        operation_timeout: float = 60.0,
    ):
        self.session = session
        self.providers = providers
        self.default = default
        self.fee_bps = fee_bps
        self.router = router
        self.max_attempts = max_attempts
        self.slow_seconds = slow_seconds
        self.operation_timeout = timedelta(seconds=operation_timeout)

    def _provider(self, name: str | None) -> PaymentProvider:
        try:
            return self.providers[name or self.default]
        except KeyError:
            raise UnknownProvider(f"Provider '{name or self.default}' is not configured") from None

    async def get_locked(self, payment_id: str) -> Payment:
        # FOR UPDATE: two requests changing one payment queue up instead of racing.
        # (SQLite ignores it; Postgres honours it.)
        # populate_existing: after a commit the row may have changed under a loaded object.
        stmt = (
            select(Payment)
            .where(Payment.id == payment_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        payment = (await self.session.execute(stmt)).scalar_one_or_none()
        if payment is None:
            raise PaymentNotFound(payment_id)
        return payment

    def busy(self, payment: Payment) -> bool:
        if payment.in_flight is None or payment.in_flight_at is None:
            return False
        since = payment.in_flight_at
        if since.tzinfo is None:  # SQLite forgets the zone
            since = since.replace(tzinfo=UTC)
        return utcnow() - since < self.operation_timeout

    async def _claim(self, payment_id: str) -> Payment:
        payment = await self.get_locked(payment_id)
        if self.busy(payment):
            operation = payment.in_flight.split(":")[0]
            raise OperationInProgress(f"A {operation} of this payment is still running")
        return payment

    async def _release_for_call(self, payment: Payment, operation: str) -> str:
        """Save the mark and give the connection back before talking to a provider."""
        mark = f"{operation}:{secrets.token_hex(3)}"
        payment.in_flight, payment.in_flight_at = mark, utcnow()
        await self.session.commit()
        return mark

    async def _take_back(self, payment_id: str, mark: str) -> tuple[Payment, bool]:
        """Lock the payment again. Clears the mark only if it is still ours: after a timeout
        another request may have claimed the payment."""
        payment = await self.get_locked(payment_id)
        ours = payment.in_flight == mark
        if ours:
            payment.in_flight, payment.in_flight_at = None, None
        return payment, ours

    @asynccontextmanager
    async def _calling(self, payment_id: str, mark: str, *, keep: bool = False):
        """If the call itself blows up, stop waiting for it. `keep` leaves the mark behind as
        "outcome unknown", for calls where a different request must not follow."""
        try:
            yield
        except BaseException:
            await self.session.rollback()
            payment = await self.get_locked(payment_id)
            if payment.in_flight == mark:
                payment.in_flight_at = None
                if not keep:
                    payment.in_flight = None
            await self.session.commit()
            raise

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
        # A call that worked but took too long still keeps the customer waiting (and during a
        # refund holds a database connection), so a slow
        # provider is treated like a failing one: the router moves on.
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

    async def _resumable(self) -> tuple[Payment | None, str | None, str | None]:
        """The payment an earlier, unfinished attempt at this same request left behind."""
        key, fingerprint = self.session.info.get("idempotency", (None, None))
        if key is None:
            return None, None, None
        payment = (
            await self.session.execute(
                select(Payment).where(Payment.create_key == key).with_for_update()
            )
        ).scalar_one_or_none()
        if payment is not None and payment.create_hash != fingerprint:
            raise IdempotencyMismatch("Idempotency-Key was already used with a different request")
        return payment, key, fingerprint

    async def _new_payment(self, **fields) -> Payment:
        payment = Payment(**fields)
        self.session.add(payment)
        try:
            await self.session.flush()
        except IntegrityError:
            await self.session.rollback()
            raise OperationInProgress("This request is already being processed") from None
        self.session.add(
            PaymentEvent(payment_id=payment.id, from_status=None, to_status=Status.CREATED.value)
        )
        return payment

    async def create(
        self,
        *,
        amount: int,
        currency: str,
        description: str | None,
        provider: str | None = None,
    ) -> Payment:
        payment, key, fingerprint = await self._resumable()
        resumed = payment is not None
        if payment is not None:
            if payment.status != Status.CREATED.value or (
                payment.provider_ref and not payment.in_flight
            ):
                return payment  # it was settled meanwhile
            if self.busy(payment):
                raise OperationInProgress("This payment is still being created")
            # Only the provider already asked: it may be holding the money, and the same
            # key makes Stripe say so. Asking another one could hold it twice. (Razorpay
            # takes no key: a repeat opens a second unpaid order.)
            chain, pinned = [payment.provider], True
        else:
            chain, pinned = await self._chain(currency, provider), provider is not None

        tried: list[str] = []
        result: ProviderResult | None = None
        for i, name in enumerate(chain):
            if len(tried) >= self.max_attempts:
                break
            permit = await self._permit(name, pinned)
            if not permit.allowed:
                continue
            impl = self._provider(name)
            tried.append(name)
            if payment is None:
                payment = await self._new_payment(
                    amount=amount,
                    currency=currency,
                    description=description,
                    provider=name,
                    create_key=key,
                    create_hash=fingerprint,
                )
            payment.provider = name
            payment_id = payment.id
            mark = await self._release_for_call(payment, "authorize")
            async with self._calling(payment_id, mark, keep=True):
                result = await self._authorize_once(impl, payment, permit)
            if result.ok or not result.soft:
                break  # done, or a real "no" that another provider would not change
            if i + 1 < len(chain) and len(tried) < self.max_attempts:
                if (await self.get_locked(payment_id)).in_flight != mark:
                    raise OperationInProgress("A retry of this request has taken over")
                await self.transition_note(
                    payment, f"{name} unavailable ({result.error_code}); trying the next provider"
                )

        if result is None:
            raise ProviderUnavailable(f"Every provider for {currency} is temporarily switched off")

        payment, ours = await self._take_back(payment.id, mark)
        if not ours and not result.ok:
            # A later attempt owns it now. Save nothing, so that its answer decides.
            raise OperationInProgress("A retry of this request has taken over")
        if resumed and result.soft and not result.ok:
            # The first attempt may hold the money, and this one learnt nothing about it.
            if ours:
                payment.in_flight = mark
            await self.session.commit()
            raise ProviderError(
                f"The authorization is still unconfirmed ({result.error_code}); try again"
            )
        if not ours and (result.ok or not result.soft):
            # A definite answer settles it, whoever asked last.
            payment.in_flight, payment.in_flight_at = None, None
        if payment.status != Status.CREATED.value:
            await self.transition_note(payment, f"late answer from {tried[-1]} ignored")
            return payment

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
        payment = await self._claim(payment_id)
        assert_transition(payment.status, Status.CAPTURED)  # reject before any provider call
        impl = self._provider(payment.provider)
        reference, amount, currency = payment.provider_ref, payment.amount, payment.currency
        mark = await self._release_for_call(payment, "capture")

        async def call():
            return await impl.capture(
                payment_id=payment_id,
                reference=reference,
                amount=amount,
                currency=currency,
                idempotency_key=f"{payment_id}:capture",
            )

        state = None
        async with self._calling(payment_id, mark):
            result = await call()
            if not result.ok and result.soft and result.ambiguous:
                result = await call()
            if not result.ok:
                # An error does not prove the money stayed put: a repeat of a capture that
                # worked is refused, and a request still running answers with a conflict.
                state = await impl.capture_state(reference=reference)

        payment, ours = await self._take_back(payment_id, mark)
        if not ours and not result.ok and state != "captured":
            raise OperationInProgress("Another operation on this payment has taken over")
        if payment.status != Status.AUTHORIZED.value:
            # Settled while we waited, by a webhook or a request that took over.
            if payment.status in (
                Status.CAPTURED.value,
                Status.PARTIALLY_REFUNDED.value,
                Status.REFUNDED.value,
            ):
                return payment
            assert_transition(payment.status, Status.CAPTURED)
        if result.ok:
            await self.transition(payment, Status.CAPTURED)
        elif state == "captured":
            await self.transition(payment, Status.CAPTURED, "capture confirmed by the provider")
        elif state == "released":
            await self.transition(payment, Status.FAILED, result.error_code)
        else:
            # "failed" is final, so it needs the provider to say the hold is gone.
            log.warning(
                "capture of %s not confirmed: %s (money %s)", payment_id, result.error_code, state
            )
            await self.session.commit()
            outcome = "did not go through" if state == "held" else "is not confirmed, retry it"
            raise ProviderError(
                f"Capture {outcome} ({result.error_code}); the payment is still authorized"
            )
        return payment

    async def cancel(self, payment_id: str) -> Payment:
        payment = await self._claim(payment_id)
        assert_transition(payment.status, Status.CANCELED)
        if payment.status == Status.CREATED and (payment.in_flight or "").startswith("authorize:"):
            # The provider may be holding the money, and "canceled" would hide that.
            raise OperationInProgress(
                "The authorization is unconfirmed; repeat the create with its Idempotency-Key"
            )
        if payment.status == Status.AUTHORIZED:
            impl, reference = self._provider(payment.provider), payment.provider_ref
            mark = await self._release_for_call(payment, "cancel")
            async with self._calling(payment_id, mark):
                result = await impl.cancel(
                    payment_id=payment_id,
                    reference=reference,
                    idempotency_key=f"{payment_id}:cancel",
                )
            payment, _ = await self._take_back(payment_id, mark)
            if payment.status == Status.CANCELED.value:
                return payment
            if not result.ok:
                await self.session.commit()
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

import asyncio
import dataclasses
import random
import secrets
from datetime import UTC, datetime

from conduit.providers.base import PaymentProvider, ProviderRecord, ProviderResult
from conduit.providers.mock_store import MemoryMockStore


class MockProvider(PaymentProvider):
    """A provider you can break: set latency, a failure rate, or switch it off."""

    name = "mock"
    currencies = frozenset({"USD", "INR"})

    def __init__(
        self,
        latency_ms: int = 0,
        failure_rate: float = 0.0,
        seed: int | None = None,
        store=None,
    ):
        self.store = store or MemoryMockStore()
        self.latency_ms = latency_ms
        self.failure_rate = failure_rate
        self.down = False
        self._rng = random.Random(seed)
        self.calls: list[tuple[str, str]] = []  # (operation, payment_id), handy in tests

    async def _run(self, op: str, payment_id: str) -> ProviderResult:
        self.calls.append((op, payment_id))
        if self.latency_ms:
            await asyncio.sleep(self.latency_ms / 1000)
        if self.down:
            return ProviderResult(
                False, error_code="provider_down", error_message="Mock is down", soft=True
            )
        if self._rng.random() < self.failure_rate:
            return ProviderResult(False, error_code="declined", error_message="Mock decline")
        return ProviderResult(True, reference="mock_" + secrets.token_hex(6))

    async def authorize(self, *, payment_id, amount, currency, idempotency_key):
        result = await self._run("authorize", payment_id)
        if result.ok:
            await self.store.put(
                ProviderRecord(
                    reference=result.reference,
                    amount=amount,
                    currency=currency,
                    status="authorized",
                    payment_id=payment_id,
                    created_at=datetime.now(UTC),
                )
            )
        return result

    async def capture(self, *, payment_id, reference, amount, currency, idempotency_key):
        result = await self._run("capture", payment_id)
        if result.ok:
            await self._update(reference, status="captured")
        return result

    async def capture_state(self, *, reference):
        record = None if self.down else await self.store.get(reference)
        states = {"captured": "captured", "authorized": "held", "canceled": "released"}
        return states.get(record.status, "unknown") if record else "unknown"

    async def refunded_total(self, *, reference):
        record = None if self.down else await self.store.get(reference)
        return record.refunded_amount if record else None

    async def cancel(self, *, payment_id, reference, idempotency_key):
        result = await self._run("cancel", payment_id)
        if result.ok:
            await self._update(reference, status="canceled")
        return result

    async def refund(self, *, payment_id, reference, amount, idempotency_key):
        result = await self._run("refund", payment_id)
        if result.ok:
            record = await self.store.get(reference)
            if record:
                await self._update(reference, refunded_amount=record.refunded_amount + amount)
        return result

    async def _update(self, reference: str, **changes) -> None:
        record = await self.store.get(reference)
        if record:
            await self.store.put(dataclasses.replace(record, **changes))

    async def report(self, *, since, until):
        return [
            r
            for r in await self.store.all()
            if r.created_at is None or since <= r.created_at <= until
        ]

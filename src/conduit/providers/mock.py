import asyncio
import random
import secrets

from conduit.providers.base import PaymentProvider, ProviderResult


class MockProvider(PaymentProvider):
    """A provider you can break: set latency, a failure rate, or switch it off."""

    name = "mock"
    currencies = frozenset({"USD", "INR"})

    def __init__(self, latency_ms: int = 0, failure_rate: float = 0.0, seed: int | None = None):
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
        return await self._run("authorize", payment_id)

    async def capture(self, *, payment_id, reference, amount, currency, idempotency_key):
        return await self._run("capture", payment_id)

    async def cancel(self, *, payment_id, reference, idempotency_key):
        return await self._run("cancel", payment_id)

    async def refund(self, *, payment_id, reference, amount, idempotency_key):
        return await self._run("refund", payment_id)

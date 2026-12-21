from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderResult:
    ok: bool
    reference: str | None = None
    error_code: str | None = None
    error_message: str | None = None


class PaymentProvider(ABC):
    """One interface for every provider. Real provider adapters implement it."""

    name: str

    @abstractmethod
    async def authorize(self, *, payment_id: str, amount: int, currency: str) -> ProviderResult: ...

    @abstractmethod
    async def capture(self, *, payment_id: str, reference: str, amount: int) -> ProviderResult: ...

    @abstractmethod
    async def cancel(self, *, payment_id: str, reference: str) -> ProviderResult: ...

    @abstractmethod
    async def refund(self, *, payment_id: str, reference: str, amount: int) -> ProviderResult: ...

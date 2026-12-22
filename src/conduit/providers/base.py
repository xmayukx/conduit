from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class ProviderResult:
    ok: bool
    reference: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    # True when the provider accepted the request but the outcome arrives later by webhook
    # (for example a Razorpay order that waits for the customer to pay).
    pending: bool = False
    # True for timeouts and 5xx: the same request may succeed elsewhere or later.
    # False for a real "no" such as a declined card.
    soft: bool = False
    # True when we cannot tell whether the provider did the work (timeout, connection error,
    # 5xx). Replaying the same idempotency key on the same provider settles it.
    ambiguous: bool = False


class PaymentProvider(ABC):
    """One interface for every provider.

    Every call carries an idempotency_key. Providers that support it use it so a
    repeated call is not performed twice on their side.
    """

    name: str
    # Currencies this provider is allowed to take. Only list what has been tried.
    currencies: frozenset[str] = frozenset()

    @abstractmethod
    async def authorize(
        self, *, payment_id: str, amount: int, currency: str, idempotency_key: str
    ) -> ProviderResult: ...

    @abstractmethod
    async def capture(
        self, *, payment_id: str, reference: str, amount: int, currency: str, idempotency_key: str
    ) -> ProviderResult: ...

    @abstractmethod
    async def cancel(
        self, *, payment_id: str, reference: str, idempotency_key: str
    ) -> ProviderResult: ...

    @abstractmethod
    async def refund(
        self, *, payment_id: str, reference: str, amount: int, idempotency_key: str
    ) -> ProviderResult: ...

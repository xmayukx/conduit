from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime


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


# What a provider says about one payment, in words that mean the same everywhere:
#   authorized  money is held, not yet taken
#   captured    money is taken (refunded_amount says how much has been given back)
#   canceled    the hold was released
#   incomplete  nothing is held: still open, abandoned or failed
RECORD_STATUSES = ("authorized", "captured", "canceled", "incomplete")


@dataclass(frozen=True)
class ProviderRecord:
    """One payment as the provider itself reports it. Input to reconciliation."""

    reference: str
    amount: int
    currency: str
    status: str
    refunded_amount: int = 0
    # Our payment id, when the provider kept the metadata we sent. None if it did not.
    payment_id: str | None = None
    # Other ids for the same payment (a Razorpay payment also has its order id).
    aliases: tuple[str, ...] = ()
    created_at: datetime | None = None


class ReportUnavailable(Exception):
    """The provider's report could not be read in full. Never treat it as "no payments"."""

    def __init__(self, code: str, message: str = ""):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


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

    async def report(self, *, since: datetime, until: datetime) -> list[ProviderRecord]:
        """Every payment the provider created in [since, until], read from the provider.

        Raises ReportUnavailable when the list cannot be read completely: a partial list
        would make real payments look as if they were missing.
        """
        raise ReportUnavailable("report_not_supported", f"{self.name} has no report")

    async def capture_state(self, *, reference: str) -> str:
        """Where the money is after a capture that did not clearly succeed.

        "captured" it was taken, "held" it is still only authorized, "released" the provider
        no longer holds it, "unknown" the provider cannot say.
        """
        return "unknown"

    async def refunded_total(self, *, reference: str) -> int | None:
        """How much of this payment the provider has given back. None if it cannot say."""
        return None

    async def payment_state(self, *, reference: str) -> str:
        """For a payment still waiting on the customer: "unpaid", "paid" or "unknown".

        "unknown" is the safe answer whenever the provider cannot say for sure. Only a
        clear "unpaid" lets the expiry sweep close the payment.
        """
        return "unknown"

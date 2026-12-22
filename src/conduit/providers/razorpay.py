import httpx

from conduit.providers._http import send
from conduit.providers.base import PaymentProvider, ProviderResult


class RazorpayProvider(PaymentProvider):
    """Razorpay in test mode.

    authorize creates an Order and returns pending: the customer pays in Razorpay's
    checkout, and the webhooks (payment.authorized, payment.captured) move the payment on.
    Test keys only.
    """

    name = "razorpay"
    currencies = frozenset({"INR"})

    def __init__(
        self,
        key_id: str,
        key_secret: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
        base_url: str = "https://api.razorpay.com",
    ):
        if not key_id.startswith("rzp_test_"):
            raise ValueError("Only Razorpay test keys (rzp_test_...) are allowed")
        self._client = httpx.AsyncClient(
            base_url=base_url, auth=(key_id, key_secret), transport=transport, timeout=timeout
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def authorize(self, *, payment_id, amount, currency, idempotency_key):
        body, failure = await send(
            self._client,
            "/v1/orders",
            json={
                "amount": amount,
                "currency": currency.upper(),
                "receipt": payment_id,
                "notes": {"payment_id": payment_id},
            },
        )
        if failure:
            return failure
        return ProviderResult(True, reference=body["id"], pending=True)

    async def capture(self, *, payment_id, reference, amount, currency, idempotency_key):
        body, failure = await send(
            self._client,
            f"/v1/payments/{reference}/capture",
            json={"amount": amount, "currency": currency.upper()},
        )
        if failure:
            return failure
        if body.get("status") != "captured":
            return ProviderResult(False, error_code=f"unexpected_status_{body.get('status')}")
        return ProviderResult(True, reference=body["id"])

    async def cancel(self, *, payment_id, reference, idempotency_key):
        # Razorpay has no API to void an authorized payment; it is refunded automatically
        # if it is not captured in time. Say so instead of pretending.
        return ProviderResult(
            False,
            error_code="cancel_not_supported",
            error_message="Razorpay cannot cancel an authorized payment",
        )

    async def refund(self, *, payment_id, reference, amount, idempotency_key):
        body, failure = await send(
            self._client,
            f"/v1/payments/{reference}/refund",
            json={"amount": amount, "notes": {"payment_id": payment_id}},
        )
        if failure:
            return failure
        return ProviderResult(True, reference=reference)

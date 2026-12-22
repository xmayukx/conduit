import httpx

from conduit.providers._http import send
from conduit.providers.base import PaymentProvider, ProviderResult

# Stripe's published test payment method: always succeeds in test mode.
TEST_PAYMENT_METHOD = "pm_card_visa"


class StripeProvider(PaymentProvider):
    """Stripe PaymentIntents in test mode.

    authorize holds the money (capture_method=manual), capture takes it. Test keys only.
    """

    name = "stripe"
    currencies = frozenset({"USD", "INR"})

    def __init__(
        self,
        secret_key: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 10.0,
        base_url: str = "https://api.stripe.com",
    ):
        if not secret_key.startswith("sk_test_"):
            raise ValueError("Only Stripe test keys (sk_test_...) are allowed")
        self._client = httpx.AsyncClient(
            base_url=base_url, auth=(secret_key, ""), transport=transport, timeout=timeout
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, data: dict, key: str, expect: set[str], *, cleanup=False):
        body, failure = await send(self._client, path, data=data, headers={"Idempotency-Key": key})
        if failure:
            return failure
        if body.get("status") not in expect:
            if cleanup and str(body.get("id", "")).startswith("pi_"):
                # E.g. requires_action (3D Secure): we fail the payment, so don't leave
                # an open PaymentIntent behind. Best effort; the failure above still stands.
                await send(
                    self._client,
                    f"/v1/payment_intents/{body['id']}/cancel",
                    data={},
                    headers={"Idempotency-Key": f"{key}:cleanup"},
                )
            return ProviderResult(False, error_code=f"unexpected_status_{body.get('status')}")
        return ProviderResult(True, reference=body.get("payment_intent") or body["id"])

    async def authorize(self, *, payment_id, amount, currency, idempotency_key):
        return await self._post(
            "/v1/payment_intents",
            {
                "amount": amount,
                "currency": currency.lower(),
                "capture_method": "manual",
                "confirm": "true",
                "payment_method": TEST_PAYMENT_METHOD,
                "automatic_payment_methods[enabled]": "true",
                "automatic_payment_methods[allow_redirects]": "never",
                "metadata[payment_id]": payment_id,
            },
            idempotency_key,
            {"requires_capture"},
            cleanup=True,
        )

    async def capture(self, *, payment_id, reference, amount, currency, idempotency_key):
        return await self._post(
            f"/v1/payment_intents/{reference}/capture",
            {"amount_to_capture": amount},
            idempotency_key,
            {"succeeded"},
        )

    async def cancel(self, *, payment_id, reference, idempotency_key):
        return await self._post(
            f"/v1/payment_intents/{reference}/cancel", {}, idempotency_key, {"canceled"}
        )

    async def refund(self, *, payment_id, reference, amount, idempotency_key):
        # A refund's own id is "re_...", but the payment is still found by payment_intent,
        # so keep the original reference on our side.
        result = await self._post(
            "/v1/refunds",
            {"payment_intent": reference, "amount": amount},
            idempotency_key,
            {"succeeded", "pending"},
        )
        return result

from datetime import UTC, datetime

import httpx

from conduit.providers._http import fetch, send
from conduit.providers.base import (
    PaymentProvider,
    ProviderRecord,
    ProviderResult,
    ReportUnavailable,
)

# Stripe's published test payment method: always succeeds in test mode.
TEST_PAYMENT_METHOD = "pm_card_visa"


# Stripe PaymentIntent status -> the common words. Anything not listed holds no money.
RECORD_STATUS = {"requires_capture": "authorized", "succeeded": "captured", "canceled": "canceled"}
PAGE_SIZE = 100
MAX_PAGES = 100  # 10,000 payments a run. More than that must fail loudly, not be cut short.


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

    async def _post(
        self, path: str, data: dict, key: str | None, expect: set[str], *, cleanup=False
    ):
        headers = {"Idempotency-Key": key} if key else {}
        body, failure = await send(self._client, path, data=data, headers=headers)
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
        # No Idempotency-Key on purpose. Stripe replays a stored 500 for a key for a day, which
        # would block every retry, and a PaymentIntent cannot be captured twice anyway.
        return await self._post(
            f"/v1/payment_intents/{reference}/capture",
            {"amount_to_capture": amount},
            None,
            {"succeeded"},
        )

    async def capture_state(self, *, reference):
        body, failure = await fetch(self._client, f"/v1/payment_intents/{reference}", {})
        if failure:
            return "unknown"
        status = body.get("status")
        if status == "succeeded":
            # A partial capture (from Stripe's dashboard) must not be booked as the full amount.
            # "unknown" leaves it for the webhook or a person to sort out.
            return "captured" if body.get("amount_received") == body.get("amount") else "unknown"
        return {"requires_capture": "held", "canceled": "released"}.get(status, "unknown")

    async def refunded_total(self, *, reference):
        body, failure = await fetch(
            self._client, f"/v1/payment_intents/{reference}", {"expand[]": "latest_charge"}
        )
        charge = None if failure else body.get("latest_charge")
        return charge.get("amount_refunded") if isinstance(charge, dict) else None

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

    async def report(self, *, since, until):
        records: list[ProviderRecord] = []
        params = {
            "created[gte]": int(since.timestamp()),
            "created[lte]": int(until.timestamp()),
            "limit": PAGE_SIZE,
            "expand[]": "data.latest_charge",  # the charge carries the refunded amount
        }
        for _ in range(MAX_PAGES):
            body, failure = await fetch(self._client, "/v1/payment_intents", params)
            if failure:
                raise ReportUnavailable(
                    failure.error_code or "report_failed", failure.error_message or ""
                )
            items = body.get("data", [])
            records.extend(_stripe_record(item) for item in items)
            if not body.get("has_more") or not items:
                return records
            params["starting_after"] = items[-1]["id"]
        raise ReportUnavailable("too_many_records", f"more than {MAX_PAGES * PAGE_SIZE}")


def _stripe_record(pi: dict) -> ProviderRecord:
    charge = pi.get("latest_charge")
    refunded = charge.get("amount_refunded", 0) if isinstance(charge, dict) else 0
    return ProviderRecord(
        reference=pi["id"],
        amount=pi["amount"],
        currency=pi["currency"].upper(),
        status=RECORD_STATUS.get(pi["status"], "incomplete"),
        refunded_amount=refunded,
        payment_id=(pi.get("metadata") or {}).get("payment_id"),
        created_at=datetime.fromtimestamp(pi["created"], UTC),
    )

from datetime import UTC, datetime

import httpx

from conduit.providers._http import fetch, send
from conduit.providers.base import (
    PaymentProvider,
    ProviderRecord,
    ProviderResult,
    ReportUnavailable,
)

# Razorpay payment status -> the common words. A refunded payment was captured first.
RECORD_STATUS = {"authorized": "authorized", "captured": "captured", "refunded": "captured"}
PAGE_SIZE = 100
MAX_PAGES = 100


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

    async def report(self, *, since, until):
        records: list[ProviderRecord] = []
        for page in range(MAX_PAGES):
            body, failure = await fetch(
                self._client,
                "/v1/payments",
                {
                    "from": int(since.timestamp()),
                    "to": int(until.timestamp()),
                    "count": PAGE_SIZE,
                    "skip": page * PAGE_SIZE,
                },
            )
            if failure:
                raise ReportUnavailable(
                    failure.error_code or "report_failed", failure.error_message or ""
                )
            items = body.get("items", [])
            records.extend(_razorpay_record(item) for item in items)
            if len(items) < PAGE_SIZE:
                return records
        raise ReportUnavailable("too_many_records", f"more than {MAX_PAGES * PAGE_SIZE}")

    async def capture_state(self, *, reference):
        body, failure = await fetch(self._client, f"/v1/payments/{reference}", {})
        if failure or not isinstance(body, dict):
            return "unknown"
        if body.get("status") == "refunded":
            # An uncaptured hold that lapses is also "refunded"; that money was never ours.
            return "captured" if body.get("captured") else "released"
        return {
            "captured": "captured",
            "authorized": "held",
            "failed": "released",
        }.get(body.get("status"), "unknown")

    async def refunded_total(self, *, reference):
        body, failure = await fetch(self._client, f"/v1/payments/{reference}", {})
        if failure or not isinstance(body, dict) or "amount_refunded" not in body:
            return None
        return body["amount_refunded"] or 0

    async def payment_state(self, *, reference):
        if not reference.startswith("order_"):
            return "unknown"  # a payment id: the customer already paid something
        body, failure = await fetch(self._client, f"/v1/orders/{reference}/payments", {})
        if failure or not isinstance(body, dict):
            return "unknown"
        statuses = {item.get("status") for item in body.get("items", [])}
        if statuses & {"authorized", "captured", "refunded"}:
            return "paid"
        if "created" in statuses:
            return "unknown"  # an attempt is still open, for example a UPI request
        return "unpaid"  # no attempts, or only failed ones


def _razorpay_record(payment: dict) -> ProviderRecord:
    notes = payment.get("notes")  # Razorpay sends [] instead of {} when there are none
    status = RECORD_STATUS.get(payment["status"], "incomplete")
    return ProviderRecord(
        reference=payment["id"],
        amount=payment["amount"],
        currency=payment["currency"].upper(),
        status=status,
        refunded_amount=payment.get("amount_refunded") or 0,
        payment_id=notes.get("payment_id") if isinstance(notes, dict) else None,
        aliases=(payment["order_id"],) if payment.get("order_id") else (),
        created_at=datetime.fromtimestamp(payment["created_at"], UTC),
    )

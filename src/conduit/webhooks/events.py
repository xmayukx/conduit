"""Turn each provider's event shape into one small, common description, then apply it."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conduit.errors import OperationInProgress, PaymentNotFound
from conduit.models import Payment
from conduit.services.payments import PaymentService
from conduit.state_machine import Status, can_transition


@dataclass(frozen=True)
class Normalized:
    # authorized | captured | canceled | failed | refunded_total | note
    kind: str
    refs: tuple[str, ...]  # any of these may match payments.provider_ref
    new_ref: str | None = None  # replace provider_ref with this (Razorpay order -> payment)
    refunded_total: int | None = None


STRIPE_KINDS = {
    "payment_intent.amount_capturable_updated": "authorized",
    "payment_intent.succeeded": "captured",
    "payment_intent.canceled": "canceled",
    "payment_intent.payment_failed": "failed",
}
RAZORPAY_KINDS = {
    "payment.authorized": "authorized",
    "payment.captured": "captured",
}


def parse_stripe(event: dict) -> Normalized | None:
    kind_name, obj = event["type"], event["data"]["object"]
    if kind_name in STRIPE_KINDS:
        return Normalized(STRIPE_KINDS[kind_name], (obj["id"],))
    if kind_name == "charge.refunded":
        return Normalized(
            "refunded_total", (obj["payment_intent"],), refunded_total=obj["amount_refunded"]
        )
    return None


def parse_razorpay(event: dict) -> Normalized | None:
    name, payload = event["event"], event["payload"]
    if name == "payment.failed":
        # One Order can have several attempts (wrong card, closed modal, retry). A failed
        # attempt must not fail our payment, and must not swap in its own payment id.
        entity = payload["payment"]["entity"]
        return Normalized("note", tuple(r for r in (entity.get("order_id"), entity["id"]) if r))
    if name in RAZORPAY_KINDS:
        entity = payload["payment"]["entity"]
        refs = tuple(r for r in (entity["id"], entity.get("order_id")) if r)
        return Normalized(RAZORPAY_KINDS[name], refs, new_ref=entity["id"])
    if name == "refund.processed":
        # Refunds are driven by our own refund calls; this is only recorded.
        return Normalized("note", (payload["refund"]["entity"]["payment_id"],))
    return None


PARSERS = {"stripe": parse_stripe, "razorpay": parse_razorpay}


async def apply_event(
    session: AsyncSession,
    provider: str,
    event_type: str,
    event: dict,
    *,
    fee_bps: int,
    operation_timeout: float = 60.0,
) -> tuple[str, str]:
    """Apply one provider event. Returns ("processed" | "ignored", note).

    Safe to run twice: an event that asks for the state we are already in changes nothing.
    Raises PaymentNotFound when the payment is not there yet; the worker retries later
    (the provider can send a webhook before our own request has committed).
    """
    parsed = PARSERS[provider](event)
    if parsed is None:
        return "ignored", f"event type {event_type} is not used"

    payment = (
        await session.execute(
            select(Payment)
            .where(Payment.provider == provider, Payment.provider_ref.in_(parsed.refs))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if payment is None:
        raise PaymentNotFound(f"no {provider} payment for {', '.join(parsed.refs)}")

    service = PaymentService(
        session, {}, "mock", fee_bps=fee_bps, operation_timeout=operation_timeout
    )
    if service.busy(payment):
        # Our own request is still waiting for this provider. Let it record the answer
        # first; the worker brings this event back.
        raise OperationInProgress(f"{payment.id} has a provider call running")
    detail = f"webhook {provider}: {event_type}"

    if parsed.new_ref and payment.provider_ref != parsed.new_ref:
        payment.provider_ref = parsed.new_ref

    if parsed.kind == "note":
        await service.transition_note(payment, detail)
        return "processed", "recorded"

    if parsed.kind == "refunded_total":
        total = min(parsed.refunded_total, payment.amount)
        if total <= payment.refunded_amount:
            return "processed", "already up to date"
        target = Status.REFUNDED if total == payment.amount else Status.PARTIALLY_REFUNDED
        if not can_transition(Status(payment.status), target):
            return "ignored", f"{payment.status} cannot become {target.value}"
        delta = total - payment.refunded_amount
        payment.refunded_amount = total
        await service.transition(
            payment, target, f"{detail} (refunded {total})", refund_amount=delta
        )
        return "processed", f"refunded total {total}"

    target = Status(parsed.kind)
    if payment.status == target:
        return "processed", f"already {target.value}"
    if not can_transition(Status(payment.status), target):
        # Late or out-of-order event. Not an error, nothing to apply.
        return "ignored", f"{payment.status} cannot become {target.value}"
    await service.transition(payment, target, detail)
    return "processed", f"moved to {target.value}"

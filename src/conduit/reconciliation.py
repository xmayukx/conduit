"""Compare what a provider says happened with what our books say.

This module is pure: records and payments in, findings out, no database and no network.
That keeps the rules easy to test hard. The job that feeds it lives in reconcile.py.

A finding is a question for a person, never an automatic fix.
"""

from dataclasses import dataclass
from datetime import datetime

from conduit.providers.base import ProviderRecord

MISSING_IN_CONDUIT = "missing_in_conduit"  # the provider holds money for a payment we lack
MISSING_AT_PROVIDER = "missing_at_provider"  # we say money moved, the provider has no trace
AMOUNT_MISMATCH = "amount_mismatch"
CURRENCY_MISMATCH = "currency_mismatch"
STATUS_MISMATCH = "status_mismatch"
REFUND_MISMATCH = "refund_mismatch"
DUPLICATE_HOLD = "duplicate_hold"  # money held twice for one payment
LEDGER_MISMATCH = "ledger_mismatch"  # our own payment and ledger disagree

KINDS = (
    MISSING_IN_CONDUIT,
    MISSING_AT_PROVIDER,
    AMOUNT_MISMATCH,
    CURRENCY_MISMATCH,
    STATUS_MISMATCH,
    REFUND_MISMATCH,
    DUPLICATE_HOLD,
    LEDGER_MISMATCH,
)

# A provider record that holds money. Everything else (canceled, incomplete) holds none.
HOLDS_MONEY = {"authorized", "captured"}
CAPTURED_FAMILY = {"captured", "partially_refunded", "refunded"}
# Our status -> the provider statuses that agree with it.
AGREES = {
    "created": {"incomplete"},
    "authorized": {"authorized"},
    "captured": {"captured"},
    "partially_refunded": {"captured"},
    "refunded": {"captured"},
    "canceled": {"canceled", "incomplete"},
    "failed": {"canceled", "incomplete"},
}
# Our statuses where the provider must have a record. A Razorpay payment still "created" has
# only an order, which is not in the payments report, so it is not one of them.
MUST_EXIST = {"authorized", *CAPTURED_FAMILY}


@dataclass(frozen=True)
class PaymentView:
    """The parts of one of our payments that reconciliation looks at."""

    id: str
    provider: str | None
    provider_ref: str | None
    amount: int
    currency: str
    status: str
    refunded_amount: int
    created_at: datetime
    # What the ledger says: money captured and money refunded, from provider_clearing.
    ledger_captured: int = 0
    ledger_refunded: int = 0
    # False while the payment may still be changing. Its comparison waits for a later run.
    settled: bool = True


@dataclass(frozen=True)
class Finding:
    kind: str
    provider: str
    payment_id: str | None
    reference: str | None
    expected: str
    actual: str
    detail: str
    subject_created_at: datetime | None = None
    # Tells apart two findings of one kind about the same payment (captured vs refunded).
    aspect: str = ""

    @property
    def fingerprint(self) -> str:
        """Names the difference, so the same one found twice is one finding."""
        parts = (self.provider, self.kind, self.payment_id or "", self.reference or "", self.aspect)
        return "|".join(parts)


def _major(amount: int) -> str:
    """Whole minor units (cents, paise) as a plain decimal: 1050 -> "10.50"."""
    sign = "-" if amount < 0 else ""
    whole, minor = divmod(abs(amount), 100)
    return f"{sign}{whole}.{minor:02d}"


def _money(amount: int, currency: str) -> str:
    return f"{_major(amount)} {currency}"


def match(
    provider: str,
    records: list[ProviderRecord],
    payments: list[PaymentView],
    *,
    due: set[str],
) -> list[Finding]:
    """Findings for one provider.

    `payments` must include every payment that any record could belong to, plus all the
    `due` ones. `due` is the set of our payment ids that must show up in this report.
    """
    by_id = {p.id: p for p in payments}
    by_ref = {(p.provider, p.provider_ref): p for p in payments if p.provider_ref}
    findings: list[Finding] = []
    matched: dict[str, list[ProviderRecord]] = {}

    unmatched: list[ProviderRecord] = []
    for r in records:
        p = by_id.get(r.payment_id) if r.payment_id else None
        if p is None:
            for ref in (r.reference, *r.aliases):
                p = by_ref.get((provider, ref))
                if p:
                    break
        if p is None:
            unmatched.append(r)
        elif p.provider != provider:
            if r.status in HOLDS_MONEY:
                findings.append(
                    Finding(
                        DUPLICATE_HOLD,
                        provider,
                        p.id,
                        r.reference,
                        f"held at {p.provider} only",
                        f"{r.status} at {provider} as well",
                        f"payment {p.id} lives at {p.provider} but {provider} also holds money",
                        p.created_at,
                    )
                )
        else:
            matched.setdefault(p.id, []).append(r)

    # A record we could not place may be a sibling of one we did: Razorpay lets one order take
    # several payment attempts, and once the webhook has swapped our reference to the first
    # payment id, only that first record still names the order.
    siblings = {a: by_id[pid] for pid, group in matched.items() for r in group for a in r.aliases}
    for r in unmatched:
        owner = next((siblings[a] for a in r.aliases if a in siblings), None)
        if owner is not None:
            matched[owner.id].append(r)
        elif r.status in HOLDS_MONEY:
            findings.append(
                Finding(
                    MISSING_IN_CONDUIT,
                    provider,
                    None,
                    r.reference,
                    "no such payment",
                    f"{r.status}, {_money(r.amount, r.currency)}",
                    f"{provider} holds money we have no payment for",
                    r.created_at,
                )
            )

    for payment_id, group in matched.items():
        p = by_id[payment_id]
        primary = _primary(p, group)
        for extra in group:
            if extra is primary:
                continue
            if extra.status in HOLDS_MONEY and primary.status in HOLDS_MONEY:
                findings.append(
                    Finding(
                        DUPLICATE_HOLD,
                        provider,
                        p.id,
                        extra.reference,
                        f"one hold ({primary.reference})",
                        f"a second {extra.status} ({extra.reference})",
                        f"{provider} holds money twice for payment {p.id}",
                        p.created_at,
                    )
                )
            elif extra.status in HOLDS_MONEY:
                # The one we know of holds nothing, but another does: we point at the wrong one.
                findings.append(
                    Finding(
                        STATUS_MISMATCH,
                        provider,
                        p.id,
                        extra.reference,
                        f"our reference {p.provider_ref}",
                        f"{extra.status} under {extra.reference}",
                        f"money is held under a reference payment {p.id} does not use",
                        p.created_at,
                    )
                )
        if p.settled:
            findings.extend(_compare(provider, p, primary))

    for payment_id in sorted(due):
        p = by_id.get(payment_id)
        if p is None or p.provider != provider or not p.settled:
            continue
        if payment_id not in matched and p.status in MUST_EXIST:
            findings.append(
                Finding(
                    MISSING_AT_PROVIDER,
                    provider,
                    p.id,
                    p.provider_ref,
                    f"{p.status}, {_money(p.amount, p.currency)}",
                    "no record",
                    f"{provider} has no record of a payment we say is {p.status}",
                    p.created_at,
                )
            )

    for p in payments:
        if p.provider == provider and p.settled and p.id in due:
            findings.extend(_check_ledger(provider, p))
    return findings


def _primary(p: PaymentView, group: list[ProviderRecord]) -> ProviderRecord:
    """Of several records for one payment, the one our payment points at.

    A Razorpay order can have several payment attempts, so several records are normal.
    """
    for r in group:
        if r.reference == p.provider_ref:
            return r
    for r in group:
        if p.provider_ref in r.aliases:
            return r
    holding = [r for r in group if r.status in HOLDS_MONEY]
    return holding[0] if len(holding) == 1 else group[0]


def _compare(provider: str, p: PaymentView, r: ProviderRecord) -> list[Finding]:
    out: list[Finding] = []

    def add(kind: str, expected: str, actual: str, detail: str) -> None:
        out.append(
            Finding(kind, provider, p.id, r.reference, expected, actual, detail, p.created_at)
        )

    if r.currency != p.currency:
        add(CURRENCY_MISMATCH, p.currency, r.currency, f"{provider} used another currency")
    if r.status != "incomplete" and r.amount != p.amount:
        add(
            AMOUNT_MISMATCH,
            _money(p.amount, p.currency),
            _money(r.amount, r.currency),
            f"{provider} and we disagree on the amount",
        )
    if r.status not in AGREES.get(p.status, set()):
        add(
            STATUS_MISMATCH,
            f"{p.status} (provider: {' or '.join(sorted(AGREES.get(p.status, {'?'})))})",
            r.status,
            f"we say {p.status}, {provider} says {r.status}",
        )
    if r.status == "captured" and r.refunded_amount != p.refunded_amount:
        add(
            REFUND_MISMATCH,
            f"{_money(p.refunded_amount, p.currency)} refunded",
            f"{_money(r.refunded_amount, r.currency)} refunded",
            f"{provider} and we disagree on how much was refunded",
        )
    return out


def _check_ledger(provider: str, p: PaymentView) -> list[Finding]:
    out: list[Finding] = []
    want_captured = p.amount if p.status in CAPTURED_FAMILY else 0
    if p.ledger_captured != want_captured:
        out.append(
            Finding(
                LEDGER_MISMATCH,
                provider,
                p.id,
                p.provider_ref,
                f"{_money(want_captured, p.currency)} captured in the ledger",
                f"{_money(p.ledger_captured, p.currency)} captured in the ledger",
                f"payment is {p.status} but the ledger disagrees on what was captured",
                p.created_at,
                "captured",
            )
        )
    if p.ledger_refunded != p.refunded_amount:
        out.append(
            Finding(
                LEDGER_MISMATCH,
                provider,
                p.id,
                p.provider_ref,
                f"{_money(p.refunded_amount, p.currency)} refunded in the ledger",
                f"{_money(p.ledger_refunded, p.currency)} refunded in the ledger",
                "payment and ledger disagree on what was refunded",
                p.created_at,
                "refunded",
            )
        )
    return out

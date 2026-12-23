"""The matcher: provider records and our payments in, findings out. No database."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from conduit import reconciliation as rc
from conduit.providers.base import ProviderRecord
from conduit.reconciliation import PaymentView, match

T0 = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)


def pay(id_="pay_1", status="captured", **kw) -> PaymentView:
    base = dict(
        provider="stripe",
        provider_ref=f"ref_{id_}",
        amount=1000,
        currency="USD",
        refunded_amount=0,
        created_at=T0,
    )
    base.update(kw)
    p = PaymentView(id=id_, status=status, **base)
    # Give it the ledger a healthy payment of this status would have.
    captured = p.amount if status in rc.CAPTURED_FAMILY else 0
    return replace(
        p,
        ledger_captured=kw.get("ledger_captured", captured),
        ledger_refunded=kw.get("ledger_refunded", p.refunded_amount),
    )


def rec(payment: PaymentView, status="captured", **kw) -> ProviderRecord:
    base = dict(
        reference=payment.provider_ref,
        amount=payment.amount,
        currency=payment.currency,
        status=status,
        payment_id=payment.id,
        created_at=T0,
    )
    base.update(kw)
    return ProviderRecord(**base)


def kinds(findings):
    return sorted(f.kind for f in findings)


def run(records, payments, due=None, provider="stripe"):
    return match(provider, records, payments, due={p.id for p in payments} if due is None else due)


# --- healthy books give no findings --------------------------------------------------------


@pytest.mark.parametrize(
    "status,record_status,refunded",
    [
        ("authorized", "authorized", 0),
        ("captured", "captured", 0),
        ("partially_refunded", "captured", 300),
        ("refunded", "captured", 1000),
        ("canceled", "canceled", 0),
        ("canceled", "incomplete", 0),
        ("failed", "incomplete", 0),
        ("failed", "canceled", 0),
        ("created", "incomplete", 0),
    ],
)
def test_matching_books_have_no_findings(status, record_status, refunded):
    p = pay(status=status, refunded_amount=refunded)
    assert run([rec(p, record_status, refunded_amount=refunded)], [p]) == []


@pytest.mark.parametrize("status", ["failed", "canceled", "created"])
def test_a_payment_that_never_held_money_needs_no_record(status):
    assert run([], [pay(status=status)]) == []


def test_records_that_hold_nothing_and_have_no_payment_are_ignored():
    p = pay()
    stray = [
        ProviderRecord("pi_x", 500, "USD", "incomplete", created_at=T0),
        ProviderRecord("pi_y", 500, "USD", "canceled", created_at=T0),
    ]
    assert run(stray, [p], due=set()) == []


# --- each kind of mistake --------------------------------------------------------------------


def test_provider_holds_money_for_a_payment_we_do_not_have():
    stray = ProviderRecord("pi_x", 500, "USD", "captured", payment_id=None, created_at=T0)
    (f,) = run([stray], [], due=set())
    assert (f.kind, f.reference, f.payment_id) == (rc.MISSING_IN_CONDUIT, "pi_x", None)
    assert f.subject_created_at == T0


def test_a_record_naming_a_payment_id_we_do_not_have_is_missing_in_conduit():
    stray = ProviderRecord("pi_x", 500, "USD", "authorized", payment_id="pay_ghost")
    assert kinds(run([stray], [], due=set())) == [rc.MISSING_IN_CONDUIT]


@pytest.mark.parametrize("status", ["authorized", "captured", "partially_refunded", "refunded"])
def test_we_say_money_moved_and_the_provider_has_nothing(status):
    p = pay(status=status, refunded_amount=100 if status == "partially_refunded" else 0)
    p = replace(p, refunded_amount=1000 if status == "refunded" else p.refunded_amount)
    p = replace(p, ledger_refunded=p.refunded_amount)
    (f,) = run([], [p])
    assert (f.kind, f.payment_id) == (rc.MISSING_AT_PROVIDER, "pay_1")


def test_a_payment_outside_the_due_set_is_not_expected_in_the_report():
    assert run([], [pay()], due=set()) == []


def test_amount_differs():
    p = pay()
    (f,) = run([rec(p, amount=999)], [p])
    assert (f.kind, f.expected, f.actual) == (rc.AMOUNT_MISMATCH, "10.00 USD", "9.99 USD")


def test_currency_differs():
    p = pay()
    assert kinds(run([rec(p, currency="INR")], [p])) == [rc.CURRENCY_MISMATCH]


@pytest.mark.parametrize(
    "ours,theirs",
    [
        ("authorized", "captured"),
        ("captured", "authorized"),
        ("captured", "canceled"),
        ("failed", "authorized"),  # money held for a payment we think failed
        ("failed", "captured"),
        ("canceled", "authorized"),
        ("created", "captured"),  # paid, and our webhook never arrived
    ],
)
def test_status_differs(ours, theirs):
    p = pay(status=ours)
    assert kinds(run([rec(p, theirs)], [p])) == [rc.STATUS_MISMATCH]


def test_refund_differs_only_when_captured():
    p = pay(status="partially_refunded", refunded_amount=300)
    assert kinds(run([rec(p, refunded_amount=200)], [p])) == [rc.REFUND_MISMATCH]
    ok = pay(status="authorized")
    assert run([rec(ok, "authorized", refunded_amount=0)], [ok]) == []


def test_every_difference_is_reported_not_just_the_first():
    p = pay()
    got = kinds(run([rec(p, "authorized", amount=5, currency="INR")], [p]))
    assert got == sorted([rc.AMOUNT_MISMATCH, rc.CURRENCY_MISMATCH, rc.STATUS_MISMATCH])


def test_an_incomplete_record_is_not_compared_on_amount():
    p = pay(status="failed")
    assert run([rec(p, "incomplete", amount=1)], [p]) == []


# --- duplicate holds -------------------------------------------------------------------------


def test_money_held_at_another_provider_for_a_payment_that_lives_elsewhere():
    p = pay(provider="razorpay", provider_ref="order_1")  # our payment ended up at Razorpay
    leftover = rec(p, "authorized", reference="pi_first_try")  # but Stripe also holds money
    (f,) = run([leftover], [p], due=set(), provider="stripe")
    assert (f.kind, f.payment_id, f.reference) == (rc.DUPLICATE_HOLD, "pay_1", "pi_first_try")


def test_a_cleaned_up_first_attempt_at_another_provider_is_fine():
    p = pay(provider="razorpay", provider_ref="order_1")
    for status in ("canceled", "incomplete"):
        assert run([rec(p, status, reference="pi_first")], [p], due=set(), provider="stripe") == []


def test_two_holds_at_one_provider_for_one_payment():
    p = pay(status="authorized")
    second = rec(p, "authorized", reference="pi_second")
    got = run([rec(p, "authorized"), second], [p])
    assert kinds(got) == [rc.DUPLICATE_HOLD]
    assert got[0].reference == "pi_second"


def test_the_stray_hold_is_blamed_whichever_order_the_provider_lists_them_in():
    p = pay(status="authorized")
    ours, stray = rec(p, "authorized"), rec(p, "authorized", reference="pi_stray")
    for records in ([ours, stray], [stray, ours]):
        (f,) = run(records, [p])
        assert (f.kind, f.reference) == (rc.DUPLICATE_HOLD, "pi_stray")


def test_razorpay_failed_first_attempt_then_a_good_one_is_normal():
    p = pay(provider="razorpay", provider_ref="pay_good", currency="INR", status="captured")
    failed = rec(p, "incomplete", reference="pay_bad", aliases=("order_1",), payment_id=None)
    good = rec(p, "captured", aliases=("order_1",), payment_id=None)
    assert run([failed, good], [p], provider="razorpay") == []


def test_razorpay_two_captured_attempts_for_one_order_is_a_double_payment():
    p = pay(provider="razorpay", provider_ref="pay_a", currency="INR", status="captured")
    a = rec(p, "captured", reference="pay_a", aliases=("order_1",), payment_id=None)
    b = rec(p, "captured", reference="pay_b", aliases=("order_1",), payment_id=None)
    p_order = replace(p, provider_ref="pay_a")
    got = run([a, b], [p_order], provider="razorpay")
    assert kinds(got) == [rc.DUPLICATE_HOLD]


def test_money_held_under_a_reference_we_do_not_use():
    p = pay(status="failed", provider_ref="ref_pay_1")
    ours = rec(p, "incomplete")
    other = rec(p, "authorized", reference="pi_other")
    assert kinds(run([ours, other], [p])) == [rc.STATUS_MISMATCH]


# --- matching by id ---------------------------------------------------------------------------


def test_razorpay_payment_is_found_through_its_order_id_before_the_webhook_swaps_it():
    p = pay(provider="razorpay", provider_ref="order_1", currency="INR", status="created")
    paid = rec(p, "captured", reference="pay_1", aliases=("order_1",), payment_id=None)
    assert kinds(run([paid], [p], provider="razorpay")) == [rc.STATUS_MISMATCH]


def test_a_razorpay_order_nobody_paid_is_not_missing_at_the_provider():
    p = pay(provider="razorpay", provider_ref="order_1", currency="INR", status="created")
    assert run([], [p], provider="razorpay") == []


def test_matching_by_reference_works_when_the_provider_kept_no_metadata():
    p = pay()
    assert run([rec(p, payment_id=None)], [p]) == []


# --- payments still moving are not judged -----------------------------------------------------


def test_a_payment_that_may_still_be_changing_is_not_compared_or_called_missing():
    p = replace(pay(), settled=False)
    assert run([rec(p, "authorized")], [p]) == []  # would be a status mismatch
    assert run([], [p]) == []  # would be missing at the provider


# --- our own ledger ----------------------------------------------------------------------------


def test_ledger_missing_a_capture():
    p = replace(pay(), ledger_captured=0)
    (f,) = run([rec(p)], [p])
    assert (f.kind, f.aspect) == (rc.LEDGER_MISMATCH, "captured")


def test_ledger_captured_for_a_payment_that_is_not_captured():
    p = replace(pay(status="authorized"), ledger_captured=1000)
    assert kinds(run([rec(p, "authorized")], [p])) == [rc.LEDGER_MISMATCH]


def test_ledger_wrong_on_refund_and_on_capture_are_two_separate_findings():
    p = replace(
        pay(status="partially_refunded", refunded_amount=300), ledger_captured=1, ledger_refunded=0
    )
    got = run([rec(p, refunded_amount=300)], [p])
    assert kinds(got) == [rc.LEDGER_MISMATCH, rc.LEDGER_MISMATCH]
    assert len({f.fingerprint for f in got}) == 2


def test_ledger_is_checked_even_when_the_provider_has_no_record_to_compare():
    p = replace(pay(status="failed"), ledger_captured=1000)
    assert kinds(run([], [p])) == [rc.LEDGER_MISMATCH]


@pytest.mark.parametrize(
    "minor,text",
    [
        (0, "0.00"),
        (5, "0.05"),
        (99, "0.99"),
        (100, "1.00"),
        (1050, "10.50"),
        (12345678, "123456.78"),
    ],
)
def test_amounts_in_findings_are_written_in_major_units(minor, text):
    assert rc._major(minor) == text
    assert rc._major(-minor) == (text if minor == 0 else "-" + text)


def test_no_finding_shows_raw_minor_units_as_if_they_were_whole_dollars():
    p = replace(
        pay(status="partially_refunded", amount=1050, refunded_amount=300),
        ledger_captured=1,
        ledger_refunded=7,
    )
    got = run([rec(p, refunded_amount=250, amount=1049)], [p])
    text = " ".join(f"{f.expected} {f.actual}" for f in got)
    assert "10.50 USD" in text and "10.49 USD" in text
    assert "3.00 USD refunded" in text and "2.50 USD refunded" in text
    assert "0.01 USD captured in the ledger" in text and "0.07 USD refunded in the ledger" in text
    assert "1050" not in text and "300 " not in text


# --- fingerprints --------------------------------------------------------------------------------


def test_the_same_difference_found_twice_has_the_same_fingerprint():
    p = pay()
    a = run([rec(p, amount=1)], [p])
    b = run([rec(p, amount=2)], [p])  # a different wrong amount is still the same problem
    assert a[0].fingerprint == b[0].fingerprint


def test_different_differences_have_different_fingerprints():
    p = pay()
    got = run([rec(p, "authorized", amount=5, currency="INR")], [p])
    assert len({f.fingerprint for f in got}) == len(got) == 3


# --- the property: every planted mistake is found, and nothing is invented -----------------


@st.composite
def worlds(draw):
    n = draw(st.integers(1, 8))
    rows = []
    for i in range(n):
        status = draw(
            st.sampled_from(
                ["authorized", "captured", "partially_refunded", "refunded", "canceled", "failed"]
            )
        )
        amount = draw(st.integers(100, 100_000))
        refunded = 0
        if status == "partially_refunded":
            refunded = draw(st.integers(1, amount - 1))
        elif status == "refunded":
            refunded = amount
        p = pay(
            f"pay_{i}",
            status,
            amount=amount,
            currency=draw(st.sampled_from(["USD", "INR"])),
            refunded_amount=refunded,
        )
        p = replace(p, ledger_refunded=refunded)
        if status == "authorized":
            r = rec(p, "authorized")
        elif status in rc.CAPTURED_FAMILY:
            r = rec(p, "captured", refunded_amount=refunded)
        elif status == "canceled":
            r = draw(st.sampled_from([None, rec(p, "canceled"), rec(p, "incomplete")]))
        else:
            r = draw(st.sampled_from([None, rec(p, "incomplete")]))
        rows.append((p, r))
    return rows


def books(rows):
    return [r for _, r in rows if r], [p for p, _ in rows]


@settings(max_examples=200, suppress_health_check=[HealthCheck.filter_too_much])
@given(worlds())
def test_consistent_books_never_raise_a_finding(rows):
    records, payments = books(rows)
    assert run(records, payments) == []


@settings(max_examples=300, suppress_health_check=[HealthCheck.filter_too_much])
@given(worlds(), st.sampled_from(rc.KINDS), st.integers(0, 50))
def test_one_planted_mistake_gives_exactly_one_finding_of_that_kind(rows, kind, pick):
    records, payments = books(rows)
    by_pay = {p.id: p for p in payments}
    with_record = [(by_pay[r.payment_id], r) for r in records]

    if kind == rc.MISSING_AT_PROVIDER:
        pool = [(p, r) for p, r in with_record if p.status in rc.MUST_EXIST]
        if not pool:
            return
        p, r = pool[pick % len(pool)]
        records = [x for x in records if x is not r]
    elif kind == rc.AMOUNT_MISMATCH:
        pool = [(p, r) for p, r in with_record if r.status != "incomplete"]
        if not pool:
            return
        p, r = pool[pick % len(pool)]
        records = [replace(x, amount=x.amount + 1) if x is r else x for x in records]
    elif kind == rc.CURRENCY_MISMATCH:
        if not with_record:
            return
        p, r = with_record[pick % len(with_record)]
        other = "INR" if r.currency == "USD" else "USD"
        records = [replace(x, currency=other) if x is r else x for x in records]
    elif kind == rc.STATUS_MISMATCH:
        pool = [(p, r) for p, r in with_record if p.status in ("authorized", *rc.CAPTURED_FAMILY)]
        if not pool:
            return
        p, r = pool[pick % len(pool)]
        # authorized <-> captured: both hold money, so amounts and refunds stay consistent.
        flipped = "captured" if r.status == "authorized" else "authorized"
        records = [replace(x, status=flipped, refunded_amount=0) if x is r else x for x in records]
        if flipped == "authorized" and p.refunded_amount:
            return  # would also be a refund mismatch; covered by its own case
    elif kind == rc.REFUND_MISMATCH:
        pool = [(p, r) for p, r in with_record if r.status == "captured"]
        if not pool:
            return
        p, r = pool[pick % len(pool)]
        records = [
            replace(x, refunded_amount=x.refunded_amount + 1) if x is r else x for x in records
        ]
    elif kind == rc.MISSING_IN_CONDUIT:
        stray = ProviderRecord("pi_stray", 5, "USD", "captured", payment_id=None, created_at=T0)
        records = [*records, stray]
    elif kind == rc.DUPLICATE_HOLD:
        if not payments:
            return
        p = payments[pick % len(payments)]
        records = [*records, rec(p, "authorized", reference="pi_extra")]
        if p.status in ("authorized", "captured", "partially_refunded", "refunded"):
            pass  # second hold at the same provider
        else:
            return  # an extra hold on a failed/canceled payment is a status mismatch instead
    else:  # LEDGER_MISMATCH
        p = payments[pick % len(payments)]
        payments = [
            replace(x, ledger_captured=x.ledger_captured + 1) if x is p else x for x in payments
        ]

    got = run(records, payments)
    assert kinds(got) == [kind], (kind, got)

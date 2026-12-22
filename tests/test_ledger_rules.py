"""Property tests for the posting rules: random inputs, the books must always balance."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from conduit import ledger
from conduit.ledger import CREDIT, DEBIT, Line

amounts = st.integers(min_value=1, max_value=100_000_000_00)
fee_rates = st.integers(min_value=0, max_value=10_000)


def net(lines, account, positive_side):
    """Sum of one account's lines, counting `positive_side` as plus and the other as minus."""
    return sum(
        ln.amount if ln.side == positive_side else -ln.amount
        for ln in lines
        if ln.account == account
    )


@given(amounts, fee_rates)
def test_capture_always_balances(amount, bps):
    lines = ledger.capture_lines(amount, bps)
    ledger.assert_balanced(lines)  # raises if debits != credits or a line is not positive
    assert all(ln.amount > 0 for ln in lines)


@given(amounts, fee_rates)
def test_capture_splits_the_amount_exactly_with_nothing_lost_to_rounding(amount, bps):
    lines = ledger.capture_lines(amount, bps)
    fee = net(lines, ledger.PROVIDER_FEES, CREDIT)
    merchant = net(lines, ledger.MERCHANT_BALANCE, CREDIT)
    assert fee == ledger.fee_for(amount, bps) == amount * bps // 10_000
    assert fee + merchant == amount
    assert net(lines, ledger.PROVIDER_CLEARING, DEBIT) == amount


@given(amounts)
def test_refund_always_balances(amount):
    ledger.assert_balanced(ledger.refund_lines(amount))


@given(
    amounts,
    fee_rates,
    st.lists(st.integers(min_value=1, max_value=100_000_000_00), max_size=12),
)
def test_capture_then_any_refunds_leaves_consistent_balances(amount, bps, wanted):
    """Refund as much as each request asks, never more than is left."""
    lines = list(ledger.capture_lines(amount, bps))
    refunded = 0
    for ask in wanted:
        part = min(ask, amount - refunded)
        if part == 0:
            break
        refund = ledger.refund_lines(part)
        ledger.assert_balanced(refund)
        lines += refund
        refunded += part

    # Together the whole history still balances, in debits and credits.
    debits = sum(ln.amount for ln in lines if ln.side == DEBIT)
    credits_ = sum(ln.amount for ln in lines if ln.side == CREDIT)
    assert debits == credits_

    fee = ledger.fee_for(amount, bps)
    assert net(lines, ledger.MERCHANT_BALANCE, CREDIT) == amount - fee - refunded
    assert net(lines, ledger.PROVIDER_CLEARING, DEBIT) == amount - refunded
    assert net(lines, ledger.PROVIDER_FEES, CREDIT) == fee


@given(amounts, st.integers(min_value=1, max_value=100_000))
def test_an_unbalanced_set_of_lines_is_always_refused(amount, off_by):
    lines = [Line("a", DEBIT, amount), Line("b", CREDIT, amount + off_by)]
    with pytest.raises(ledger.LedgerError):
        ledger.assert_balanced(lines)


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [Line("a", DEBIT, 5)],
        [Line("a", DEBIT, 0), Line("b", CREDIT, 0)],
        [Line("a", DEBIT, -5), Line("b", CREDIT, -5)],
        [Line("a", "sideways", 5), Line("b", CREDIT, 5)],
    ],
)
def test_malformed_transactions_are_refused(lines):
    with pytest.raises(ledger.LedgerError):
        ledger.assert_balanced(lines)


def test_the_worked_example_from_the_docs():
    lines = ledger.capture_lines(12999, 200)
    assert lines == [
        Line(ledger.PROVIDER_CLEARING, DEBIT, 12999),
        Line(ledger.MERCHANT_BALANCE, CREDIT, 12740),
        Line(ledger.PROVIDER_FEES, CREDIT, 259),
    ]


def test_a_free_capture_writes_no_zero_line():
    lines = ledger.capture_lines(10, 0)
    assert [ln.account for ln in lines] == [ledger.PROVIDER_CLEARING, ledger.MERCHANT_BALANCE]
    ledger.assert_balanced(lines)


def test_fee_inputs_are_checked():
    with pytest.raises(ledger.LedgerError):
        ledger.fee_for(100, 10_001)
    with pytest.raises(ledger.LedgerError):
        ledger.fee_for(-1, 200)

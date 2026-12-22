"""Double-entry ledger: the posting rules, and the code that saves them.

Money moves as lines. Every transaction has debit lines and credit lines that add up to the
same amount, in one currency. Rows are only ever added; a mistake is fixed with a new
transaction that cancels it. Amounts are whole minor units (cents, paise), never floats.

Accounts, and what a capture of 12999 with a 2% fee writes:

    Dr provider_clearing  12999     money the provider is holding for us
    Cr merchant_balance   12740     what we owe the merchant
    Cr provider_fees        259     what the provider keeps
"""

from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from conduit.models import LedgerEntry, LedgerTransaction, Payment

PROVIDER_CLEARING = "provider_clearing"
MERCHANT_BALANCE = "merchant_balance"
PROVIDER_FEES = "provider_fees"

DEBIT, CREDIT = "debit", "credit"
CAPTURE, REFUND = "capture", "refund"


class LedgerError(Exception):
    """A bug in our own posting code, never a user mistake. Surfaces as a 500."""


@dataclass(frozen=True)
class Line:
    account: str
    side: str
    amount: int


def fee_for(amount: int, fee_bps: int) -> int:
    """Provider fee, rounded down. Basis points: 200 = 2%."""
    if amount < 0 or not 0 <= fee_bps <= 10_000:
        raise LedgerError(f"bad fee inputs: amount={amount} fee_bps={fee_bps}")
    return amount * fee_bps // 10_000


def capture_lines(amount: int, fee_bps: int) -> list[Line]:
    fee = fee_for(amount, fee_bps)
    lines = [
        Line(PROVIDER_CLEARING, DEBIT, amount),
        Line(MERCHANT_BALANCE, CREDIT, amount - fee),
        Line(PROVIDER_FEES, CREDIT, fee),
    ]
    return [line for line in lines if line.amount > 0]


def refund_lines(amount: int) -> list[Line]:
    """The merchant gives the money back. The fee is not returned, as with Stripe."""
    return [Line(MERCHANT_BALANCE, DEBIT, amount), Line(PROVIDER_CLEARING, CREDIT, amount)]


def assert_balanced(lines: list[Line]) -> None:
    if len(lines) < 2:
        raise LedgerError("a transaction needs at least two lines")
    if any(line.amount <= 0 for line in lines):
        raise LedgerError("every line must be a positive amount")
    if any(line.side not in (DEBIT, CREDIT) for line in lines):
        raise LedgerError("every line must be a debit or a credit")
    debits = sum(line.amount for line in lines if line.side == DEBIT)
    credits_ = sum(line.amount for line in lines if line.side == CREDIT)
    if debits != credits_:
        raise LedgerError(f"unbalanced: debits {debits} != credits {credits_}")


async def post(
    session: AsyncSession, payment: Payment, kind: str, seq: int, lines: list[Line]
) -> LedgerTransaction:
    """Check the lines balance, then save them as one transaction."""
    assert_balanced(lines)
    tx = LedgerTransaction(payment_id=payment.id, kind=kind, seq=seq, currency=payment.currency)
    session.add(tx)
    await session.flush()
    session.add_all(
        LedgerEntry(transaction_id=tx.id, account=ln.account, side=ln.side, amount=ln.amount)
        for ln in lines
    )
    await session.flush()
    return tx


async def payment_ledger(session: AsyncSession, payment_id: str):
    """(transaction, [entries]) pairs for one payment, oldest first."""
    txs = (
        (
            await session.execute(
                select(LedgerTransaction)
                .where(LedgerTransaction.payment_id == payment_id)
                .order_by(LedgerTransaction.id)
            )
        )
        .scalars()
        .all()
    )
    out = []
    for tx in txs:
        entries = (
            (
                await session.execute(
                    select(LedgerEntry)
                    .where(LedgerEntry.transaction_id == tx.id)
                    .order_by(LedgerEntry.id)
                )
            )
            .scalars()
            .all()
        )
        out.append((tx, list(entries)))
    return out


async def account_totals(
    session: AsyncSession, payment_id: str | None = None
) -> dict[tuple[str, str], dict[str, int]]:
    """{(currency, account): {"debit": n, "credit": n}} for everything, or one payment.

    Currencies are never mixed: each currency has its own set of totals.
    """
    stmt = select(
        LedgerTransaction.currency, LedgerEntry.account, LedgerEntry.side, LedgerEntry.amount
    ).join(LedgerTransaction, LedgerTransaction.id == LedgerEntry.transaction_id)
    if payment_id:
        stmt = stmt.where(LedgerTransaction.payment_id == payment_id)
    totals: dict[tuple[str, str], dict[str, int]] = defaultdict(lambda: {DEBIT: 0, CREDIT: 0})
    for currency, account, side, amount in (await session.execute(stmt)).all():
        totals[(currency, account)][side] += amount
    return dict(totals)

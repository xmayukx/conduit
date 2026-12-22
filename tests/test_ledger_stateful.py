"""Throw random payment histories at the real service and check the books after every step.

Hypothesis picks the actions (create, capture, cancel, refund, provider failures, replayed
and out-of-order webhooks) and their order, then shrinks any failing run to a short one.
After each step the invariants below must hold. Set TEST_DATABASE_URL to run it on Postgres.
"""

import asyncio
import os
import shutil
import tempfile

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    Bundle,
    RuleBasedStateMachine,
    initialize,
    invariant,
    rule,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import create_async_engine

from conduit import ledger
from conduit.db import Base, make_sessionmaker
from conduit.errors import ConduitError
from conduit.ledger import CREDIT, DEBIT, Line
from conduit.models import LedgerEntry, LedgerTransaction, OutboxEvent, Payment, PaymentEvent
from conduit.outbox import EVENT_FOR_STATUS
from conduit.providers.mock import MockProvider
from conduit.services.payments import PaymentService
from conduit.state_machine import Status
from conduit.webhooks.events import apply_event

CAPTURED_EVER = {"captured", "partially_refunded", "refunded"}
REFUND_STATUSES = {"partially_refunded", "refunded"}


class FakeStripe(MockProvider):
    name = "stripe"


class LedgerMachine(RuleBasedStateMachine):
    payments = Bundle("payments")

    def __init__(self):
        super().__init__()
        self.loop = asyncio.new_event_loop()
        self.tmp = tempfile.mkdtemp()
        url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{self.tmp}/m.db"
        self.engine = create_async_engine(url)
        self.sessionmaker = make_sessionmaker(self.engine)
        self.provider = FakeStripe()
        self.fee_bps = 0
        self.run(self._reset())

    def teardown(self):
        self.run(self.engine.dispose())
        self.loop.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run(self, coro):
        return self.loop.run_until_complete(coro)

    async def _reset(self):
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)

    # ---- helpers ----

    async def _service_call(self, fn):
        """Like one API request: one transaction, committed on success, undone on a refusal."""
        async with self.sessionmaker() as s:
            svc = PaymentService(s, {"stripe": self.provider}, "stripe", fee_bps=self.fee_bps)
            try:
                result = await fn(svc)
                await s.commit()
                return result
            except ConduitError:
                await s.rollback()
                return None

    async def _ledger_count(self):
        async with self.sessionmaker() as s:
            return (await s.execute(select(func.count(LedgerEntry.id)))).scalar_one()

    async def _ref(self, payment_id):
        async with self.sessionmaker() as s:
            return (
                await s.execute(select(Payment.provider_ref).where(Payment.id == payment_id))
            ).scalar_one()

    async def _webhook(self, event):
        async with self.sessionmaker() as s:
            await apply_event(s, "stripe", event["type"], event, fee_bps=self.fee_bps)
            await s.commit()

    # ---- the actions ----

    @initialize(bps=st.integers(min_value=0, max_value=10_000))
    def choose_fee(self, bps):
        self.fee_bps = bps

    @rule(fail=st.booleans())
    def provider_mode(self, fail):
        self.provider.failure_rate = 1.0 if fail else 0.0

    @rule(
        target=payments,
        amount=st.integers(min_value=1, max_value=1_000_000),
        currency=st.sampled_from(["INR", "USD"]),
    )
    def create(self, amount, currency):
        payment = self.run(
            self._service_call(
                lambda svc: svc.create(amount=amount, currency=currency, description=None)
            )
        )
        return payment.id

    @rule(pid=payments)
    def capture(self, pid):
        self.run(self._service_call(lambda svc: svc.capture(pid)))

    @rule(pid=payments)
    def cancel(self, pid):
        self.run(self._service_call(lambda svc: svc.cancel(pid)))

    @rule(pid=payments, amount=st.one_of(st.none(), st.integers(1, 1_200_000)))
    def refund(self, pid, amount):
        self.run(self._service_call(lambda svc: svc.refund(pid, amount)))

    @rule(pid=payments)
    def webhook_capture_replayed(self, pid):
        ref = self.run(self._ref(pid))
        if ref is None:
            return
        event = {"type": "payment_intent.succeeded", "data": {"object": {"id": ref}}}
        self.run(self._webhook(event))
        before = self.run(self._ledger_count())
        self.run(self._webhook(event))  # the same event again
        assert self.run(self._ledger_count()) == before, "a replay wrote more money lines"

    @rule(pid=payments, total=st.integers(min_value=1, max_value=1_200_000))
    def webhook_refund_replayed(self, pid, total):
        ref = self.run(self._ref(pid))
        if ref is None:
            return
        event = {
            "type": "charge.refunded",
            "data": {"object": {"payment_intent": ref, "amount_refunded": total}},
        }
        self.run(self._webhook(event))
        before = self.run(self._ledger_count())
        self.run(self._webhook(event))
        assert self.run(self._ledger_count()) == before, "a replay wrote more money lines"

    @rule(
        pid=payments,
        kind=st.sampled_from(
            [
                "payment_intent.amount_capturable_updated",
                "payment_intent.canceled",
                "payment_intent.payment_failed",
            ]
        ),
    )
    def webhook_other(self, pid, kind):
        ref = self.run(self._ref(pid))
        if ref is not None:
            self.run(self._webhook({"type": kind, "data": {"object": {"id": ref}}}))

    # ---- the rules that must always hold ----

    @invariant()
    def the_books_are_in_order(self):
        self.run(self._check())

    async def _check(self):
        async with self.sessionmaker() as s:
            payments = (await s.execute(select(Payment))).scalars().all()
            txs = (await s.execute(select(LedgerTransaction))).scalars().all()
            entries = (await s.execute(select(LedgerEntry))).scalars().all()
            events = (await s.execute(select(PaymentEvent).order_by(PaymentEvent.id))).scalars()
            outbox = (await s.execute(select(OutboxEvent).order_by(OutboxEvent.id))).scalars()
            events, outbox = list(events), list(outbox)

        by_tx: dict[int, list[Line]] = {}
        for e in entries:
            by_tx.setdefault(e.transaction_id, []).append(Line(e.account, e.side, e.amount))

        # 1. every transaction balances, and has at least two positive lines
        for tx in txs:
            ledger.assert_balanced(by_tx.get(tx.id, []))

        # 2. in each currency, total debits equal total credits
        sums: dict[str, int] = {}
        for tx in txs:
            for ln in by_tx[tx.id]:
                sums[tx.currency] = sums.get(tx.currency, 0) + (
                    ln.amount if ln.side == DEBIT else -ln.amount
                )
        assert all(v == 0 for v in sums.values()), f"currency out of balance: {sums}"

        # 3. each payment's ledger matches its state
        for p in payments:
            mine = [tx for tx in txs if tx.payment_id == p.id]
            lines = [ln for tx in mine for ln in by_tx[tx.id]]
            assert all(tx.currency == p.currency for tx in mine), "currency changed"
            assert 0 <= p.refunded_amount <= p.amount

            captures = [tx for tx in mine if tx.kind == ledger.CAPTURE]
            refunds = sorted((tx for tx in mine if tx.kind == ledger.REFUND), key=lambda t: t.seq)
            assert len(captures) == (1 if p.status in CAPTURED_EVER else 0), p.status

            if p.status not in CAPTURED_EVER:
                assert not lines and p.refunded_amount == 0
                continue

            fee = ledger.fee_for(p.amount, self.fee_bps)

            def net(account, plus, lines=lines):
                return sum(
                    ln.amount if ln.side == plus else -ln.amount
                    for ln in lines
                    if ln.account == account
                )

            assert net(ledger.MERCHANT_BALANCE, CREDIT) == p.amount - fee - p.refunded_amount
            assert net(ledger.PROVIDER_CLEARING, DEBIT) == p.amount - p.refunded_amount
            assert net(ledger.PROVIDER_FEES, CREDIT) == fee

            # refunds add up, one after another, with no gaps or repeats
            running = 0
            for tx in refunds:
                assert tx.seq == running, "refund written out of order or twice"
                running += next(
                    ln.amount for ln in by_tx[tx.id] if ln.account == ledger.MERCHANT_BALANCE
                )
            assert running == p.refunded_amount

            if p.refunded_amount == 0:
                assert p.status == "captured"
            elif p.refunded_amount < p.amount:
                assert p.status == "partially_refunded"
            else:
                assert p.status == "refunded"

        # 4. one outbox message per real status change, in order
        for p in payments:
            expected = [
                EVENT_FOR_STATUS[Status(e.to_status)]
                for e in events
                if e.payment_id == p.id
                and e.from_status is not None
                and (e.from_status != e.to_status or e.to_status in REFUND_STATUSES)
            ]
            assert [o.event_type for o in outbox if o.payment_id == p.id] == expected


LedgerMachine.TestCase.settings = settings(
    max_examples=int(os.environ.get("LEDGER_EXAMPLES", "100")),
    stateful_step_count=30,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)

TestLedgerStateful = LedgerMachine.TestCase

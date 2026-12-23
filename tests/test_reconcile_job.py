"""The reconciliation job against real payments made through the API, on a mock provider
whose books we can plant mistakes in."""

import dataclasses
import itertools
from datetime import UTC, datetime, timedelta

import fakeredis
import pytest
from sqlalchemy import delete, select, update

from conduit import reconciliation as rc
from conduit.config import Settings
from conduit.models import (
    LedgerEntry,
    LedgerTransaction,
    Payment,
    ReconciliationFinding,
    ReconciliationRun,
)
from conduit.providers.base import ReportUnavailable
from conduit.reconcile import Reconciler, next_run_after

_keys = itertools.count()


async def make(client, amount=1000, currency="usd"):
    r = await client.post(
        "/payments",
        json={"amount": amount, "currency": currency},
        headers={"Idempotency-Key": f"k-{next(_keys)}"},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


async def capture(client, pid):
    assert (await client.post(f"/payments/{pid}/capture")).status_code == 200


async def refund(client, pid, amount):
    r = await client.post(f"/payments/{pid}/refund", json={"amount": amount})
    assert r.status_code == 200, r.text


class World:
    """A handful of payments in every healthy state."""

    async def build(self, client, provider):
        self.authorized = await make(client)
        self.captured = await make(client)
        await capture(client, self.captured)
        self.partial = await make(client, 2000)
        await capture(client, self.partial)
        await refund(client, self.partial, 500)
        self.refunded = await make(client, 3000)
        await capture(client, self.refunded)
        await refund(client, self.refunded, 3000)
        self.canceled = await make(client)
        assert (await client.post(f"/payments/{self.canceled}/cancel")).status_code == 200
        provider.failure_rate = 1.0
        self.failed = await make(client)
        provider.failure_rate = 0.0
        return self


def reconciler(sessionmaker, provider, *, redis=None, extra=None, now=None):
    providers = {"mock": provider, **(extra or {})}
    when = now or datetime.now(UTC) + timedelta(hours=1)  # long after everything has settled
    return Reconciler(
        sessionmaker,
        providers,
        redis or fakeredis.FakeAsyncRedis(decode_responses=True),
        Settings(),
        clock=lambda: when,
    )


async def findings(sessionmaker, **where):
    async with sessionmaker() as s:
        q = select(ReconciliationFinding).order_by(ReconciliationFinding.id)
        for k, v in where.items():
            q = q.where(getattr(ReconciliationFinding, k) == v)
        return list((await s.execute(q)).scalars())


async def record_of(provider, payment_id, sessionmaker=None):
    for r in await provider.store.all():
        if r.payment_id == payment_id:
            return r
    raise AssertionError(f"no record for {payment_id}")


async def snapshot(sessionmaker):
    """Everything the job must not touch."""
    async with sessionmaker() as s:
        pays = [
            (p.id, p.status, p.amount, p.refunded_amount, p.provider_ref, p.updated_at)
            for p in (await s.execute(select(Payment).order_by(Payment.id))).scalars()
        ]
        tx = (await s.execute(select(LedgerTransaction.id))).all()
        entries = (await s.execute(select(LedgerEntry.id, LedgerEntry.amount))).all()
        return pays, tx, entries


# --- healthy books -------------------------------------------------------------------------------


async def test_healthy_books_reconcile_with_no_findings(client, sessionmaker, provider):
    await World().build(client, provider)
    (result,) = await reconciler(sessionmaker, provider).run_all()
    assert (result.status, result.findings_open) == ("ok", 0)
    assert result.records_seen == 5  # the declined payment left nothing at the provider
    assert result.payments_checked == 6
    assert await findings(sessionmaker) == []
    async with sessionmaker() as s:
        run = (await s.execute(select(ReconciliationRun))).scalar_one()
    assert (run.status, run.provider, run.error) == ("ok", "mock", None)
    assert run.finished_at is not None


async def test_a_run_with_nothing_to_check_is_fine(client, sessionmaker, provider):
    (result,) = await reconciler(sessionmaker, provider).run_all()
    assert (result.status, result.records_seen, result.payments_checked) == ("ok", 0, 0)


# --- every kind of planted mistake is found ------------------------------------------------------


async def test_every_planted_mistake_is_found_and_blamed_on_the_right_payment(
    client, sessionmaker, provider
):
    # One fresh payment per mistake, so each finding can be matched to its cause.
    cases = {}
    for name in ("missing", "amount", "currency", "status", "refund", "duplicate", "ledger"):
        cases[name] = await make(client, 1000 + len(cases))
        if name in ("refund", "ledger"):
            await capture(client, cases[name])
    store = provider.store

    await store.delete((await record_of(provider, cases["missing"])).reference)
    r = await record_of(provider, cases["amount"])
    await store.put(dataclasses.replace(r, amount=r.amount + 1))
    r = await record_of(provider, cases["currency"])
    await store.put(dataclasses.replace(r, currency="INR"))
    r = await record_of(provider, cases["status"])
    await store.put(dataclasses.replace(r, status="captured"))
    r = await record_of(provider, cases["refund"])
    await store.put(dataclasses.replace(r, refunded_amount=7))
    r = await record_of(provider, cases["duplicate"])
    await store.put(dataclasses.replace(r, reference="mock_second_hold"))  # a second hold
    await store.put(  # money held for a payment we have never heard of
        dataclasses.replace(
            r, reference="mock_stray", payment_id=None, created_at=datetime.now(UTC)
        )
    )
    async with sessionmaker() as s:  # our own ledger loses the capture
        tx = (
            (
                await s.execute(
                    select(LedgerTransaction.id).where(
                        LedgerTransaction.payment_id == cases["ledger"]
                    )
                )
            )
            .scalars()
            .all()
        )
        await s.execute(delete(LedgerEntry).where(LedgerEntry.transaction_id.in_(tx)))
        await s.execute(delete(LedgerTransaction).where(LedgerTransaction.id.in_(tx)))
        await s.commit()

    before = await snapshot(sessionmaker)
    (result,) = await reconciler(sessionmaker, provider).run_all()

    got = {(f.kind, f.payment_id) for f in await findings(sessionmaker)}
    assert got == {
        (rc.MISSING_AT_PROVIDER, cases["missing"]),
        (rc.AMOUNT_MISMATCH, cases["amount"]),
        (rc.CURRENCY_MISMATCH, cases["currency"]),
        (rc.STATUS_MISMATCH, cases["status"]),
        (rc.REFUND_MISMATCH, cases["refund"]),
        (rc.DUPLICATE_HOLD, cases["duplicate"]),
        (rc.MISSING_IN_CONDUIT, None),
        (rc.LEDGER_MISMATCH, cases["ledger"]),
    }
    assert result.findings_open == 8
    assert {f.kind for f in await findings(sessionmaker)} == set(rc.KINDS)  # all eight kinds
    assert await snapshot(sessionmaker) == before  # the job only reads: nothing was "fixed"


# --- reruns, fixes and reviews -------------------------------------------------------------------


async def test_running_again_updates_findings_instead_of_duplicating_them(
    client, sessionmaker, provider
):
    pid = await make(client)
    await provider.store.delete((await record_of(provider, pid)).reference)
    job = reconciler(sessionmaker, provider)
    (first,) = await job.run_all()
    (second,) = await job.run_all()
    (finding,) = await findings(sessionmaker)
    assert (finding.first_run_id, finding.last_run_id) == (first.run_id, second.run_id)
    assert second.findings_open == 1


async def test_fixing_the_cause_resolves_only_that_finding(client, sessionmaker, provider):
    a, b = await make(client), await make(client)
    ra, rb = await record_of(provider, a), await record_of(provider, b)
    await provider.store.delete(ra.reference)
    await provider.store.delete(rb.reference)
    job = reconciler(sessionmaker, provider)
    await job.run_all()
    await provider.store.put(ra)  # the provider's record turns up after all

    (result,) = await job.run_all()
    by_payment = {f.payment_id: f.status for f in await findings(sessionmaker)}
    assert by_payment == {a: "resolved", b: "open"}
    assert result.findings_open == 1


async def test_a_finding_that_comes_back_is_reopened(client, sessionmaker, provider):
    pid = await make(client)
    rec = await record_of(provider, pid)
    job = reconciler(sessionmaker, provider)
    await provider.store.delete(rec.reference)
    await job.run_all()
    await provider.store.put(rec)
    await job.run_all()
    await provider.store.delete(rec.reference)
    await job.run_all()
    (finding,) = await findings(sessionmaker)
    assert finding.status == "open"


async def test_a_reviewed_finding_stays_reviewed_while_it_is_still_true(
    client, sessionmaker, provider
):
    pid = await make(client)
    await provider.store.delete((await record_of(provider, pid)).reference)
    job = reconciler(sessionmaker, provider)
    await job.run_all()
    async with sessionmaker() as s:
        await s.execute(update(ReconciliationFinding).values(status="reviewed"))
        await s.commit()
    (result,) = await job.run_all()
    (finding,) = await findings(sessionmaker)
    assert finding.status == "reviewed"
    assert result.findings_open == 0  # someone is on it, so it is no longer "open"


# --- when the report cannot be read --------------------------------------------------------------


async def test_a_report_that_fails_is_a_failed_run_and_changes_no_finding(
    client, sessionmaker, provider
):
    pid = await make(client)
    await provider.store.delete((await record_of(provider, pid)).reference)
    job = reconciler(sessionmaker, provider)
    await job.run_all()
    assert len(await findings(sessionmaker)) == 1

    async def broken(**_):
        raise ReportUnavailable("http_503", "Provider error")

    provider.report = broken
    (result,) = await job.run_all()
    assert (result.status, result.error) == ("failed", "http_503: Provider error")
    (finding,) = await findings(sessionmaker)
    assert finding.status == "open"  # not resolved just because we could not look
    async with sessionmaker() as s:
        last = (
            (await s.execute(select(ReconciliationRun).order_by(ReconciliationRun.id.desc())))
            .scalars()
            .first()
        )
    assert (last.status, last.error) == ("failed", "http_503: Provider error")


async def test_a_failed_report_does_not_call_every_payment_missing(client, sessionmaker, provider):
    await World().build(client, provider)

    async def broken(**_):
        raise ReportUnavailable("provider_unreachable")

    provider.report = broken
    (result,) = await reconciler(sessionmaker, provider).run_all()
    assert result.status == "failed"
    assert await findings(sessionmaker) == []


async def test_an_unexpected_crash_is_a_failed_run_and_the_other_providers_still_run(
    client, sessionmaker, provider
):
    class Crashing:
        name = "other"

        async def report(self, **_):
            raise RuntimeError("boom")

    results = await reconciler(sessionmaker, provider, extra={"other": Crashing()}).run_all()
    by_name = {r.provider: r for r in results}
    assert by_name["mock"].status == "ok"
    assert by_name["other"].status == "failed" and "boom" in by_name["other"].error


async def test_a_provider_that_has_no_report_is_a_failed_run_not_a_crash(
    client, sessionmaker, provider
):
    from conduit.providers.base import PaymentProvider

    bare = type("Bare", (provider.__class__,), {"report": PaymentProvider.report})()
    bare.name = "bare"
    (result,) = await reconciler(sessionmaker, provider, extra={"bare": bare}).run_all(["bare"])
    assert (result.status, result.error) == (
        "failed",
        "report_not_supported: bare has no report",
    )


# --- locks, settling and the window --------------------------------------------------------------


async def test_a_run_already_in_progress_is_skipped_without_a_row(client, sessionmaker, provider):
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    await redis.set("recon:lock:mock", "1", ex=60)
    (result,) = await reconciler(sessionmaker, provider, redis=redis).run_all()
    assert result.status == "skipped"
    async with sessionmaker() as s:
        assert (await s.execute(select(ReconciliationRun))).first() is None


async def test_the_lock_is_released_after_a_run(client, sessionmaker, provider):
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    job = reconciler(sessionmaker, provider, redis=redis)
    await job.run_all()
    assert await redis.get("recon:lock:mock") is None
    (second,) = await job.run_all()
    assert second.status == "ok"


async def test_payments_too_new_to_trust_are_left_for_the_next_run(client, sessionmaker, provider):
    pid = await make(client)
    await provider.store.delete((await record_of(provider, pid)).reference)
    # "now" is only seconds after the payment: inside the settle time.
    job = reconciler(sessionmaker, provider, now=datetime.now(UTC) + timedelta(seconds=5))
    (result,) = await job.run_all()
    assert (result.status, result.payments_checked) == ("ok", 0)
    assert await findings(sessionmaker) == []


async def test_a_payment_that_changed_after_the_window_closed_is_not_judged_yet(
    client, sessionmaker, provider
):
    pid = await make(client)
    await provider.store.delete((await record_of(provider, pid)).reference)
    old = datetime.now(UTC) - timedelta(hours=2)
    async with sessionmaker() as s:  # created long ago but touched just now
        await s.execute(update(Payment).where(Payment.id == pid).values(created_at=old))
        await s.commit()
    job = reconciler(sessionmaker, provider, now=datetime.now(UTC) + timedelta(seconds=30))
    (result,) = await job.run_all()
    assert result.payments_checked == 1
    assert await findings(sessionmaker) == []  # skipped, not called missing


async def test_a_finding_stays_open_while_its_payment_is_still_moving(
    client, sessionmaker, provider
):
    pid = await make(client)
    await provider.store.delete((await record_of(provider, pid)).reference)
    await reconciler(sessionmaker, provider).run_all()
    assert [f.status for f in await findings(sessionmaker)] == ["open"]

    old = datetime.now(UTC) - timedelta(hours=2)
    async with sessionmaker() as s:  # the payment is touched again, just now
        await s.execute(update(Payment).where(Payment.id == pid).values(created_at=old))
        await s.commit()
    soon = reconciler(sessionmaker, provider, now=datetime.now(UTC) + timedelta(seconds=30))
    await soon.run_all()  # it cannot judge this payment yet, so it must not call it fixed
    assert [f.status for f in await findings(sessionmaker)] == ["open"]


async def test_payments_older_than_the_lookback_are_not_checked(client, sessionmaker, provider):
    pid = await make(client)
    await provider.store.delete((await record_of(provider, pid)).reference)
    job = reconciler(sessionmaker, provider, now=datetime.now(UTC) + timedelta(days=3))
    (result,) = await job.run_all()
    assert result.payments_checked == 0
    assert await findings(sessionmaker) == []


async def test_an_explicit_window_overrides_the_default(client, sessionmaker, provider):
    pid = await make(client)
    await provider.store.delete((await record_of(provider, pid)).reference)
    now = datetime.now(UTC)
    job = reconciler(sessionmaker, provider, now=now + timedelta(days=3))
    (result,) = await job.run_all(since=now - timedelta(hours=1), until=now + timedelta(hours=1))
    assert result.payments_checked == 1
    assert [f.kind for f in await findings(sessionmaker)] == [rc.MISSING_AT_PROVIDER]


# --- schedule ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "now,hour,expected",
    [
        (datetime(2026, 12, 20, 1, 0, tzinfo=UTC), 2, datetime(2026, 12, 20, 2, 0, tzinfo=UTC)),
        (datetime(2026, 12, 20, 2, 0, tzinfo=UTC), 2, datetime(2026, 12, 21, 2, 0, tzinfo=UTC)),
        (datetime(2026, 12, 20, 23, 59, tzinfo=UTC), 2, datetime(2026, 12, 21, 2, 0, tzinfo=UTC)),
        (datetime(2026, 12, 31, 5, 0, tzinfo=UTC), 2, datetime(2027, 1, 1, 2, 0, tzinfo=UTC)),
    ],
)
def test_next_run_is_the_next_time_the_hour_comes_round(now, hour, expected):
    assert next_run_after(now, hour) == expected

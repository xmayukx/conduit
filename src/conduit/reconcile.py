"""The reconciliation job: read each provider's report and compare it with our books.

    python -m conduit.reconcile                  # check every provider once
    python -m conduit.reconcile --provider stripe --hours 48
    python -m conduit.reconcile --loop           # every day at RECON_HOUR_UTC

It only reads from the providers and only writes findings. It never changes a payment or the
ledger: a difference is a question for a person.
"""

import argparse
import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from conduit import ledger
from conduit.config import Settings, get_settings
from conduit.db import make_engine, make_sessionmaker
from conduit.models import (
    LedgerEntry,
    LedgerTransaction,
    Payment,
    ReconciliationFinding,
    ReconciliationRun,
    utcnow,
)
from conduit.providers.base import PaymentProvider, ProviderRecord, ReportUnavailable
from conduit.providers.registry import build_registry
from conduit.reconciliation import Finding, PaymentView, match

CHUNK = 500  # keeps IN (...) lists small


def aware(value: datetime) -> datetime:
    """SQLite hands back naive datetimes. Everything we store is UTC."""
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def chunks(items: list, size: int = CHUNK):
    for i in range(0, len(items), size):
        yield items[i : i + size]


@dataclass(frozen=True)
class RunResult:
    run_id: int | None
    provider: str
    status: str  # ok | failed | skipped
    records_seen: int = 0
    payments_checked: int = 0
    findings_open: int = 0
    error: str | None = None


class Reconciler:
    def __init__(
        self,
        sessionmaker: async_sessionmaker,
        providers: dict[str, PaymentProvider],
        redis: Redis,
        settings: Settings,
        *,
        clock: Callable[[], datetime] = utcnow,
    ):
        self.sessionmaker = sessionmaker
        self.providers = providers
        self.redis = redis
        self.settings = settings
        self.clock = clock

    async def run_all(
        self,
        names: list[str] | None = None,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> list[RunResult]:
        results = []
        for name in names or sorted(self.providers):
            results.append(await self.run_provider(name, since=since, until=until))
        return results

    async def run_provider(
        self, name: str, *, since: datetime | None = None, until: datetime | None = None
    ) -> RunResult:
        s = self.settings
        provider = self.providers[name]
        lock = f"recon:lock:{name}"
        try:
            if not await self.redis.set(lock, "1", nx=True, ex=s.recon_lock_seconds):
                return RunResult(None, name, "skipped", error="another run is in progress")
        except RedisError:
            pass  # a lock only prevents wasted work; running twice is harmless

        try:
            until = until or self.clock() - timedelta(seconds=s.recon_settle_seconds)
            since = since or until - timedelta(hours=s.recon_lookback_hours)
            async with self.sessionmaker() as session:
                run = ReconciliationRun(provider=name, window_start=since, window_end=until)
                session.add(run)
                await session.commit()
                run_id = run.id

            try:
                overlap = timedelta(seconds=s.recon_overlap_seconds)
                records = await provider.report(since=since - overlap, until=until)
                return await self._judge(name, run_id, records, since, until)
            except Exception as exc:  # one provider's trouble must not stop the others
                # A report we could not read says nothing about our books: record the failure
                # and leave every existing finding exactly as it was.
                reason = str(exc) if isinstance(exc, ReportUnavailable) else repr(exc)
                async with self.sessionmaker() as session:
                    run = await session.get(ReconciliationRun, run_id)
                    run.status, run.error, run.finished_at = "failed", reason[:500], utcnow()
                    await session.commit()
                return RunResult(run_id, name, "failed", error=reason[:500])
        finally:
            try:
                await self.redis.delete(lock)
            except RedisError:
                pass

    async def _judge(
        self,
        name: str,
        run_id: int,
        records: list[ProviderRecord],
        since: datetime,
        until: datetime,
    ) -> RunResult:
        async with self.sessionmaker() as session:
            payments, due = await self._load_payments(session, name, records, since, until)
            findings = match(name, records, payments, due=due)
            unsettled = {p.id for p in payments if not p.settled}
            await self._save(
                session, name, run_id, findings, records, payments, unsettled, since, until
            )

            run = await session.get(ReconciliationRun, run_id)
            open_count = await session.scalar(
                select(func.count())
                .select_from(ReconciliationFinding)
                .where(
                    ReconciliationFinding.provider == name, ReconciliationFinding.status == "open"
                )
            )
            run.status, run.finished_at = "ok", utcnow()
            run.records_seen, run.payments_checked = len(records), len(due)
            run.findings_open = open_count or 0
            await session.commit()
        return RunResult(run_id, name, "ok", len(records), len(due), open_count or 0)

    async def _load_payments(self, session, name, records, since, until):
        rows: dict[str, Payment] = {}
        due_rows = await session.execute(
            select(Payment).where(
                Payment.provider == name, Payment.created_at >= since, Payment.created_at <= until
            )
        )
        for p in due_rows.scalars():
            rows[p.id] = p
        due = set(rows)

        ids = sorted({r.payment_id for r in records if r.payment_id})
        refs = sorted({ref for r in records for ref in (r.reference, *r.aliases)})
        for part in chunks(ids):
            for p in (await session.execute(select(Payment).where(Payment.id.in_(part)))).scalars():
                rows[p.id] = p
        for part in chunks(refs):
            found = await session.execute(
                select(Payment).where(Payment.provider == name, Payment.provider_ref.in_(part))
            )
            for p in found.scalars():
                rows[p.id] = p

        captured, refunded = await self._ledger_totals(session, list(rows))
        views = [
            PaymentView(
                id=p.id,
                provider=p.provider,
                provider_ref=p.provider_ref,
                amount=p.amount,
                currency=p.currency,
                status=p.status,
                refunded_amount=p.refunded_amount,
                created_at=aware(p.created_at),
                ledger_captured=captured.get(p.id, 0),
                ledger_refunded=refunded.get(p.id, 0),
                settled=aware(p.updated_at) <= until,
            )
            for p in rows.values()
        ]
        return views, due

    async def _ledger_totals(self, session, payment_ids: list[str]):
        captured: dict[str, int] = {}
        refunded: dict[str, int] = {}
        for part in chunks(payment_ids):
            result = await session.execute(
                select(
                    LedgerTransaction.payment_id,
                    LedgerTransaction.kind,
                    LedgerEntry.side,
                    func.sum(LedgerEntry.amount),
                )
                .join(LedgerEntry, LedgerEntry.transaction_id == LedgerTransaction.id)
                .where(
                    LedgerEntry.account == ledger.PROVIDER_CLEARING,
                    LedgerTransaction.payment_id.in_(part),
                )
                .group_by(LedgerTransaction.payment_id, LedgerTransaction.kind, LedgerEntry.side)
            )
            for payment_id, kind, side, total in result:
                if kind == "capture" and side == "debit":
                    captured[payment_id] = int(total)
                elif kind == "refund" and side == "credit":
                    refunded[payment_id] = int(total)
        return captured, refunded

    async def _save(
        self,
        session,
        name,
        run_id,
        findings: list[Finding],
        records,
        payments,
        unsettled,
        since,
        until,
    ) -> None:
        by_print = {f.fingerprint: f for f in findings}
        existing: dict[str, ReconciliationFinding] = {}
        for part in chunks(list(by_print)):
            rows = await session.execute(
                select(ReconciliationFinding).where(ReconciliationFinding.fingerprint.in_(part))
            )
            existing.update({row.fingerprint: row for row in rows.scalars()})

        for fp, f in by_print.items():
            row = existing.get(fp)
            if row is None:
                session.add(
                    ReconciliationFinding(
                        fingerprint=fp,
                        provider=f.provider,
                        kind=f.kind,
                        payment_id=f.payment_id,
                        reference=f.reference,
                        expected=f.expected[:255],
                        actual=f.actual[:255],
                        detail=f.detail[:255],
                        first_run_id=run_id,
                        last_run_id=run_id,
                        subject_created_at=f.subject_created_at,
                    )
                )
                continue
            row.expected, row.actual, row.detail = f.expected[:255], f.actual[:255], f.detail[:255]
            row.last_run_id = run_id
            if row.status == "resolved":  # it came back
                row.status, row.reviewed_at = "open", None

        # Anything we used to report that is no longer true is resolved, but only if this run
        # could have seen it: a payment skipped because it is still moving stays as it was.
        overlap = timedelta(seconds=self.settings.recon_overlap_seconds)
        loaded = {p.id for p in payments}
        refs = {ref for r in records for ref in (r.reference, *r.aliases)}
        stale = await session.execute(
            select(ReconciliationFinding).where(
                ReconciliationFinding.provider == name,
                ReconciliationFinding.status.in_(("open", "reviewed")),
                ReconciliationFinding.fingerprint.not_in(list(by_print) or [""]),
            )
        )
        for row in stale.scalars():
            if row.payment_id in unsettled:
                continue
            created = aware(row.subject_created_at) if row.subject_created_at else None
            in_window = created is not None and since - overlap <= created <= until
            if in_window or row.payment_id in loaded or row.reference in refs:
                row.status = "resolved"
        await session.flush()


def next_run_after(now: datetime, hour_utc: int) -> datetime:
    target = now.replace(hour=hour_utc, minute=0, second=0, microsecond=0)
    return target if target > now else target + timedelta(days=1)


def summarize(result: RunResult) -> str:
    if result.status == "ok":
        return (
            f"{result.provider}: checked {result.records_seen} provider records and "
            f"{result.payments_checked} payments, {result.findings_open} open findings"
        )
    return f"{result.provider}: {result.status} ({result.error})"


async def amain(args: argparse.Namespace) -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    redis = Redis.from_url(settings.redis_url, decode_responses=True)
    registry = build_registry(settings, redis)
    reconciler = Reconciler(make_sessionmaker(engine), registry, redis, settings)
    names = args.provider or None
    since = until = None
    if args.hours:
        until = utcnow() - timedelta(seconds=settings.recon_settle_seconds)
        since = until - timedelta(hours=args.hours)
    try:
        while True:
            results = await reconciler.run_all(names, since=since, until=until)
            for result in results:
                print(summarize(result), flush=True)
            if not args.loop:
                return 1 if any(r.status == "failed" for r in results) else 0
            wake = next_run_after(utcnow(), settings.recon_hour_utc)
            print(f"next run at {wake.isoformat()}", flush=True)
            await asyncio.sleep((wake - utcnow()).total_seconds())
    finally:
        for impl in registry.values():
            if hasattr(impl, "aclose"):
                await impl.aclose()
        await redis.aclose()
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare provider reports with our books")
    parser.add_argument("--provider", action="append", help="only this provider (repeatable)")
    parser.add_argument("--hours", type=int, help="look back this many hours")
    parser.add_argument("--loop", action="store_true", help="run every day at RECON_HOUR_UTC")
    raise SystemExit(asyncio.run(amain(parser.parse_args())))


if __name__ == "__main__":
    main()

"""Read endpoints for the dashboard, and the two reconciliation actions."""

from datetime import timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Header, HTTPException, Query, Request
from sqlalchemy import distinct, func, select

from conduit.api.admin import require_admin
from conduit.models import (
    Payment,
    PaymentEvent,
    ReconciliationFinding,
    ReconciliationRun,
    utcnow,
)
from conduit.reconciliation import KINDS
from conduit.schemas import (
    CurrencySummary,
    FindingOut,
    FindingPage,
    ReconciliationSummary,
    RunOut,
    RunRequest,
    RunResultOut,
    SummaryOut,
)

router = APIRouter(tags=["dashboard"])

CAPTURED = ("captured", "partially_refunded", "refunded")
SUCCEEDED = ("authorized", *CAPTURED)
FINDING_STATUSES = ("open", "reviewed", "resolved")


@router.get("/summary", response_model=SummaryOut)
async def summary(request: Request, hours: Annotated[int, Query(ge=1, le=24 * 90)] = 24):
    """Totals for payments created in the last `hours`. One block per currency: INR and USD
    are different money, so they are never added together."""
    since = utcnow() - timedelta(hours=hours)
    async with request.app.state.sessionmaker() as session:
        rows = (
            await session.execute(
                select(
                    Payment.currency,
                    Payment.status,
                    func.count(),
                    func.coalesce(func.sum(Payment.amount), 0),
                    func.coalesce(func.sum(Payment.refunded_amount), 0),
                )
                .where(Payment.created_at >= since)
                .group_by(Payment.currency, Payment.status)
            )
        ).all()
        failovers = await session.scalar(
            select(func.count(distinct(PaymentEvent.payment_id))).where(
                PaymentEvent.created_at >= since,
                PaymentEvent.detail.like("authorized by % after % failed"),
            )
        )
        open_findings = await session.scalar(
            select(func.count())
            .select_from(ReconciliationFinding)
            .where(ReconciliationFinding.status == "open")
        )

    by_currency: dict[str, dict] = {}
    for currency, status, count, amount, refunded in rows:
        c = by_currency.setdefault(
            currency,
            {"payments": 0, "captured_count": 0, "volume": 0, "refunded": 0, "failed": 0, "ok": 0},
        )
        c["payments"] += count
        if status in CAPTURED:
            c["captured_count"] += count
            c["volume"] += int(amount)
            c["refunded"] += int(refunded)
        if status in SUCCEEDED:
            c["ok"] += count
        if status == "failed":
            c["failed"] += count
    currencies = [
        CurrencySummary(
            currency=currency,
            payments=c["payments"],
            captured_count=c["captured_count"],
            volume=c["volume"],
            refunded=c["refunded"],
            net=c["volume"] - c["refunded"],
            failed=c["failed"],
            success_rate=(
                round(c["ok"] / (c["ok"] + c["failed"]), 4) if c["ok"] + c["failed"] else None
            ),
        )
        for currency, c in sorted(by_currency.items())
    ]
    return SummaryOut(
        hours=hours,
        since=since,
        currencies=currencies,
        failovers=failovers or 0,
        reconciliation_open=open_findings or 0,
    )


@router.get("/reconciliation/summary", response_model=ReconciliationSummary)
async def reconciliation_summary(request: Request):
    async with request.app.state.sessionmaker() as session:
        counts = (
            await session.execute(
                select(
                    ReconciliationFinding.status, ReconciliationFinding.kind, func.count()
                ).group_by(ReconciliationFinding.status, ReconciliationFinding.kind)
            )
        ).all()
        latest = (
            select(func.max(ReconciliationRun.id)).group_by(ReconciliationRun.provider)
        ).scalar_subquery()
        runs = (
            await session.execute(
                select(ReconciliationRun)
                .where(ReconciliationRun.id.in_(latest))
                .order_by(ReconciliationRun.provider)
            )
        ).scalars()
        last_runs = [RunOut.model_validate(r) for r in runs]
    by_kind = {kind: 0 for kind in KINDS}
    totals = {"open": 0, "reviewed": 0}
    for status, kind, count in counts:
        if status in totals:
            totals[status] += count
        if status == "open":
            by_kind[kind] = by_kind.get(kind, 0) + count
    return {**totals, "by_kind": by_kind, "last_runs": last_runs}


@router.get("/reconciliation/findings", response_model=FindingPage)
async def list_findings(
    request: Request,
    status: Literal["open", "reviewed", "resolved", "all"] = "open",
    kind: Annotated[str | None, Query(max_length=32)] = None,
    provider: Annotated[str | None, Query(max_length=32)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    where = []
    if status != "all":
        where.append(ReconciliationFinding.status == status)
    if kind:
        where.append(ReconciliationFinding.kind == kind)
    if provider:
        where.append(ReconciliationFinding.provider == provider)
    async with request.app.state.sessionmaker() as session:
        total = await session.scalar(
            select(func.count()).select_from(ReconciliationFinding).where(*where)
        )
        rows = (
            await session.execute(
                select(ReconciliationFinding)
                .where(*where)
                .order_by(ReconciliationFinding.id.desc())
                .limit(limit)
                .offset(offset)
            )
        ).scalars()
        items = [FindingOut.model_validate(f) for f in rows]
    return {"items": items, "total": total or 0, "limit": limit, "offset": offset}


@router.get("/reconciliation/runs", response_model=list[RunOut])
async def list_runs(request: Request, limit: Annotated[int, Query(ge=1, le=100)] = 20):
    async with request.app.state.sessionmaker() as session:
        rows = (
            await session.execute(
                select(ReconciliationRun).order_by(ReconciliationRun.id.desc()).limit(limit)
            )
        ).scalars()
        return [RunOut.model_validate(r) for r in rows]


@router.post("/reconciliation/findings/{finding_id}/review", response_model=FindingOut)
async def review_finding(
    request: Request, finding_id: int, x_admin_token: Annotated[str | None, Header()] = None
):
    """A person has looked at it. It stays in the list, and stops counting as open."""
    require_admin(request, x_admin_token)
    async with request.app.state.sessionmaker() as session:
        finding = await session.get(ReconciliationFinding, finding_id, with_for_update=True)
        if finding is None:
            raise HTTPException(404, f"No finding {finding_id}")
        if finding.status == "resolved":
            raise HTTPException(409, "That finding is already resolved")
        if finding.status == "open":
            finding.status, finding.reviewed_at = "reviewed", utcnow()
            await session.commit()
        return FindingOut.model_validate(finding)


@router.post("/reconciliation/runs", response_model=list[RunResultOut])
async def run_reconciliation(
    request: Request,
    payload: RunRequest | None = None,
    x_admin_token: Annotated[str | None, Header()] = None,
):
    """Check now instead of waiting for the daily run. Only reads from the providers."""
    require_admin(request, x_admin_token)
    reconciler = request.app.state.reconciler
    names = payload.providers if payload and payload.providers else None
    unknown = [n for n in names or [] if n not in request.app.state.providers]
    if unknown:
        raise HTTPException(422, f"Unknown provider: {', '.join(unknown)}")
    results = await reconciler.run_all(names)
    return [
        {
            "run_id": r.run_id,
            "provider": r.provider,
            "status": r.status,
            "records_seen": r.records_seen,
            "payments_checked": r.payments_checked,
            "findings_open": r.findings_open,
            "error": r.error,
        }
        for r in results
    ]

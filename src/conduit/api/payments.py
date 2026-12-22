from typing import Annotated

from fastapi import APIRouter, Body, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession

from conduit.schemas import PaymentCreate, PaymentDetail, PaymentOut, RefundRequest
from conduit.services.payments import PaymentService

router = APIRouter(prefix="/payments", tags=["payments"])

KeyRequired = Annotated[str, Header(min_length=1, max_length=255)]
KeyOptional = Annotated[str | None, Header(min_length=1, max_length=255)]


def _out(payment) -> dict:
    return PaymentOut.model_validate(payment).model_dump(mode="json")


def _svc(request: Request, session: AsyncSession) -> PaymentService:
    return PaymentService(session, request.app.state.providers, request.app.state.default_provider)


@router.post("", status_code=201)
async def create_payment(request: Request, payload: PaymentCreate, idempotency_key: KeyRequired):
    async def work(session: AsyncSession):
        payment = await _svc(request, session).create(**payload.model_dump())
        return 201, _out(payment)

    return await request.app.state.idempotency.execute(request, idempotency_key, work)


@router.get("/{payment_id}", response_model=PaymentDetail)
async def get_payment(request: Request, payment_id: str):
    async with request.app.state.sessionmaker() as session:
        payment, events = await _svc(request, session).get(payment_id)
    return {**_out(payment), "events": events}


@router.post("/{payment_id}/capture")
async def capture_payment(request: Request, payment_id: str, idempotency_key: KeyOptional = None):
    async def work(session: AsyncSession):
        return 200, _out(await _svc(request, session).capture(payment_id))

    return await request.app.state.idempotency.execute(request, idempotency_key, work)


@router.post("/{payment_id}/cancel")
async def cancel_payment(request: Request, payment_id: str, idempotency_key: KeyOptional = None):
    async def work(session: AsyncSession):
        return 200, _out(await _svc(request, session).cancel(payment_id))

    return await request.app.state.idempotency.execute(request, idempotency_key, work)


@router.post("/{payment_id}/refund")
async def refund_payment(
    request: Request,
    payment_id: str,
    payload: Annotated[RefundRequest | None, Body()] = None,
    idempotency_key: KeyOptional = None,
):
    amount = payload.amount if payload else None

    async def work(session: AsyncSession):
        return 200, _out(await _svc(request, session).refund(payment_id, amount))

    return await request.app.state.idempotency.execute(request, idempotency_key, work)

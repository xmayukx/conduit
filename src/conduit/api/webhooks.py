import json

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import IntegrityError

from conduit.models import WebhookEvent
from conduit.webhooks.signatures import verify_razorpay, verify_stripe

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


async def _store(request: Request, provider: str, event_id: str, event: dict, event_type: str):
    """Save the event and answer fast. The worker does the real work later."""
    try:
        async with request.app.state.sessionmaker() as session:
            session.add(
                WebhookEvent(
                    provider=provider, event_id=event_id, event_type=event_type, payload=event
                )
            )
            await session.commit()
    except IntegrityError:
        return JSONResponse({"status": "duplicate"})  # already stored: acknowledge, do nothing
    request.app.state.webhook_wakeup.set()
    return JSONResponse({"status": "received"})


def _bad(code: int, detail: str) -> JSONResponse:
    return JSONResponse({"error": "WebhookRejected", "detail": detail}, status_code=code)


@router.post("/stripe")
async def stripe_webhook(request: Request):
    secret = request.app.state.settings.stripe_webhook_secret
    if not secret:
        return _bad(503, "Stripe webhooks are not configured")
    body = await request.body()
    if not verify_stripe(body, request.headers.get("stripe-signature", ""), secret):
        return _bad(400, "Invalid signature")
    try:
        event = json.loads(body)
        return await _store(request, "stripe", event["id"], event, event["type"])
    except (ValueError, KeyError, TypeError):
        return _bad(400, "Malformed event")


@router.post("/razorpay")
async def razorpay_webhook(request: Request):
    secret = request.app.state.settings.razorpay_webhook_secret
    if not secret:
        return _bad(503, "Razorpay webhooks are not configured")
    body = await request.body()
    if not verify_razorpay(body, request.headers.get("x-razorpay-signature", ""), secret):
        return _bad(400, "Invalid signature")
    event_id = request.headers.get("x-razorpay-event-id")
    if not event_id:
        return _bad(400, "Missing X-Razorpay-Event-Id")
    try:
        event = json.loads(body)
        return await _store(request, "razorpay", event_id, event, event["event"])
    except (ValueError, KeyError, TypeError):
        return _bad(400, "Malformed event")

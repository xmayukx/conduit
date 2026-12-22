import asyncio
import hashlib
import hmac
import json
import time
from datetime import timedelta

import fakeredis
import httpx
import pytest
from sqlalchemy import select

from conduit.config import Settings
from conduit.main import create_app
from conduit.models import DeadLetterEvent, PaymentEvent, WebhookEvent, utcnow
from conduit.providers.razorpay import RazorpayProvider
from conduit.providers.stripe import StripeProvider

STRIPE_SECRET, RZP_SECRET = "whsec_test", "rzp_whsec"


def stripe_handler(request):
    path = request.url.path
    if path == "/v1/payment_intents":
        return httpx.Response(200, json={"id": "pi_1", "status": "requires_capture"})
    if path.endswith("/capture"):
        return httpx.Response(200, json={"id": "pi_1", "status": "succeeded"})
    if path.endswith("/cancel"):
        return httpx.Response(200, json={"id": "pi_1", "status": "canceled"})
    if path == "/v1/refunds":
        return httpx.Response(
            200, json={"id": "re_1", "status": "succeeded", "payment_intent": "pi_1"}
        )
    return httpx.Response(404)


def razorpay_handler(request):
    if request.url.path == "/v1/orders":
        return httpx.Response(200, json={"id": "order_1", "status": "created"})
    return httpx.Response(404)


@pytest.fixture
async def app(sessionmaker):
    return create_app(
        Settings(
            webhook_worker_enabled=False,
            stripe_webhook_secret=STRIPE_SECRET,
            razorpay_webhook_secret=RZP_SECRET,
            webhook_max_attempts=3,
        ),
        redis=fakeredis.FakeAsyncRedis(decode_responses=True),
        providers={
            "stripe": StripeProvider("sk_test_x", transport=httpx.MockTransport(stripe_handler)),
            "razorpay": RazorpayProvider(
                "rzp_test_x", "s", transport=httpx.MockTransport(razorpay_handler)
            ),
        },
        sessionmaker=sessionmaker,
    )


@pytest.fixture
async def client(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


@pytest.fixture
def worker(app):
    return app.state.webhook_worker


def stripe_event(event_id, type_, obj):
    body = json.dumps({"id": event_id, "type": type_, "data": {"object": obj}}).encode()
    t = int(time.time())
    sig = hmac.new(STRIPE_SECRET.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return body, {"Stripe-Signature": f"t={t},v1={sig}", "content-type": "application/json"}


def razorpay_event(event_id, name, payload):
    body = json.dumps({"event": name, "payload": payload}).encode()
    sig = hmac.new(RZP_SECRET.encode(), body, hashlib.sha256).hexdigest()
    return body, {
        "X-Razorpay-Signature": sig,
        "X-Razorpay-Event-Id": event_id,
        "content-type": "application/json",
    }


async def post(client, path, event):
    body, headers = event
    return await client.post(path, content=body, headers=headers)


async def new_payment(client, provider, key, **extra):
    r = await client.post(
        "/payments",
        json={"amount": 1000, "currency": "inr", "provider": provider, **extra},
        headers={"Idempotency-Key": key},
    )
    assert r.status_code == 201, r.text
    return r.json()


async def get(client, pid):
    return (await client.get(f"/payments/{pid}")).json()


async def rows(sessionmaker, model, *where):
    async with sessionmaker() as s:
        return (await s.execute(select(model).where(*where))).scalars().all()


# ---- receiving ----


async def test_bad_signature_rejected_and_nothing_stored(client, sessionmaker):
    body, headers = stripe_event("evt_1", "payment_intent.succeeded", {"id": "pi_1"})
    headers["Stripe-Signature"] = "t=1,v1=00"
    r = await client.post("/webhooks/stripe", content=body, headers=headers)
    assert r.status_code == 400
    assert await rows(sessionmaker, WebhookEvent) == []


async def test_razorpay_missing_event_id_rejected(client):
    body, headers = razorpay_event("x", "payment.captured", {})
    del headers["X-Razorpay-Event-Id"]
    assert (
        await client.post("/webhooks/razorpay", content=body, headers=headers)
    ).status_code == 400


async def test_unconfigured_secret_returns_503(sessionmaker):
    app = create_app(
        # Pin the secrets: Settings() reads .env, which may hold real sandbox values.
        Settings(
            webhook_worker_enabled=False, stripe_webhook_secret="", razorpay_webhook_secret=""
        ),
        redis=fakeredis.FakeAsyncRedis(decode_responses=True),
        sessionmaker=sessionmaker,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/webhooks/stripe", content=b"{}")).status_code == 503


async def test_unknown_provider_in_payment_request_is_422(client):
    r = await client.post(
        "/payments",
        json={"amount": 5, "currency": "usd", "provider": "paypal"},
        headers={"Idempotency-Key": "u"},
    )
    assert r.status_code == 422


# ---- applying ----


async def test_stripe_flow_via_webhooks(client, worker, sessionmaker):
    p = await new_payment(client, "stripe", "s1")
    assert p["status"] == "authorized" and p["provider_ref"] == "pi_1"
    await client.post(f"/payments/{p['id']}/capture")  # our own call already captured it
    r = await post(
        client,
        "/webhooks/stripe",
        stripe_event("evt_a", "payment_intent.succeeded", {"id": "pi_1"}),
    )
    assert r.json() == {"status": "received"}
    assert await worker.process_pending() == 1
    (ev,) = await rows(sessionmaker, WebhookEvent)
    assert (ev.status, ev.note) == ("processed", "already captured")
    got = await get(client, p["id"])
    assert [e["to_status"] for e in got["events"]].count("captured") == 1


async def test_stripe_webhook_can_drive_the_state(client, worker):
    p = await new_payment(client, "stripe", "s2")
    await post(
        client,
        "/webhooks/stripe",
        stripe_event("evt_b", "payment_intent.succeeded", {"id": "pi_1"}),
    )
    await worker.process_pending()
    assert (await get(client, p["id"]))["status"] == "captured"


async def test_stripe_refund_webhook_sets_refunded_total(client, worker):
    p = await new_payment(client, "stripe", "s3")
    await client.post(f"/payments/{p['id']}/capture")
    ev = stripe_event(
        "evt_r", "charge.refunded", {"payment_intent": "pi_1", "amount_refunded": 400}
    )
    await post(client, "/webhooks/stripe", ev)
    await worker.process_pending()
    got = await get(client, p["id"])
    assert (got["status"], got["refunded_amount"]) == ("partially_refunded", 400)


async def test_replaying_one_webhook_100_times_changes_state_once(client, worker, sessionmaker):
    await new_payment(client, "stripe", "s4")
    ev = stripe_event("evt_same", "payment_intent.succeeded", {"id": "pi_1"})
    results = [await post(client, "/webhooks/stripe", ev) for _ in range(100)]
    assert {r.status_code for r in results} == {200}
    assert [r.json()["status"] for r in results].count("received") == 1
    await worker.process_pending()
    await worker.process_pending()
    assert len(await rows(sessionmaker, WebhookEvent)) == 1
    moves = await rows(sessionmaker, PaymentEvent, PaymentEvent.to_status == "captured")
    assert len(moves) == 1


async def test_concurrent_duplicate_deliveries_store_one_event(client, worker, sessionmaker):
    await new_payment(client, "stripe", "s5")
    ev = stripe_event("evt_par", "payment_intent.succeeded", {"id": "pi_1"})
    rs = await asyncio.gather(*[post(client, "/webhooks/stripe", ev) for _ in range(20)])
    assert {r.status_code for r in rs} == {200}
    assert len(await rows(sessionmaker, WebhookEvent)) == 1


async def test_out_of_order_event_is_ignored_not_an_error(client, worker, sessionmaker):
    p = await new_payment(client, "stripe", "s6")
    await client.post(f"/payments/{p['id']}/cancel")
    await post(
        client,
        "/webhooks/stripe",
        stripe_event("evt_late", "payment_intent.succeeded", {"id": "pi_1"}),
    )
    await worker.process_pending()
    (ev,) = await rows(sessionmaker, WebhookEvent)
    assert ev.status == "ignored" and "canceled cannot become captured" in ev.note
    assert (await get(client, p["id"]))["status"] == "canceled"


async def test_unused_event_types_are_ignored(client, worker, sessionmaker):
    await post(
        client, "/webhooks/stripe", stripe_event("evt_x", "customer.created", {"id": "cus_1"})
    )
    await worker.process_pending()
    (ev,) = await rows(sessionmaker, WebhookEvent)
    assert ev.status == "ignored"


async def test_razorpay_flow_pending_until_webhooks(client, worker):
    p = await new_payment(client, "razorpay", "r1")
    assert (p["status"], p["provider_ref"]) == ("created", "order_1")
    entity = {"id": "pay_rzp1", "order_id": "order_1", "amount": 1000}
    await post(
        client,
        "/webhooks/razorpay",
        razorpay_event("ev1", "payment.authorized", {"payment": {"entity": entity}}),
    )
    await worker.process_pending()
    got = await get(client, p["id"])
    assert (got["status"], got["provider_ref"]) == ("authorized", "pay_rzp1")
    await post(
        client,
        "/webhooks/razorpay",
        razorpay_event("ev2", "payment.captured", {"payment": {"entity": entity}}),
    )
    await worker.process_pending()
    assert (await get(client, p["id"]))["status"] == "captured"


async def test_razorpay_failed_attempt_does_not_fail_the_payment(client, worker):
    # Real sequence seen in the sandbox: a card is refused, then the customer pays again.
    p = await new_payment(client, "razorpay", "r2")
    bad = {"id": "pay_bad", "order_id": "order_1"}
    await post(
        client,
        "/webhooks/razorpay",
        razorpay_event("ev3", "payment.failed", {"payment": {"entity": bad}}),
    )
    await worker.process_pending()
    got = await get(client, p["id"])
    assert (got["status"], got["provider_ref"]) == ("created", "order_1")

    good = {"id": "pay_good", "order_id": "order_1"}
    await post(
        client,
        "/webhooks/razorpay",
        razorpay_event("ev4", "payment.authorized", {"payment": {"entity": good}}),
    )
    await worker.process_pending()
    got = await get(client, p["id"])
    assert (got["status"], got["provider_ref"]) == ("authorized", "pay_good")


# ---- retries and dead letter ----


async def test_event_before_payment_exists_is_retried_with_backoff(client, worker, sessionmaker):
    await post(
        client,
        "/webhooks/stripe",
        stripe_event("evt_early", "payment_intent.succeeded", {"id": "pi_1"}),
    )
    now = utcnow()
    assert await worker.process_pending(now=now) == 1  # fails: no payment yet
    (ev,) = await rows(sessionmaker, WebhookEvent)
    assert (ev.status, ev.attempts) == ("pending", 1)
    assert "PaymentNotFound" in ev.last_error
    assert await worker.process_pending(now=now) == 0  # not due yet
    # the payment appears; the retry after the delay succeeds
    p = await new_payment(client, "stripe", "s7")
    assert await worker.process_pending(now=now + timedelta(seconds=3)) == 1
    (ev,) = await rows(sessionmaker, WebhookEvent)
    assert ev.status in {"processed"} and ev.last_error is None
    assert (await get(client, p["id"]))["status"] == "captured"


async def test_backoff_doubles_and_is_capped(worker):
    assert [worker.backoff(n).total_seconds() for n in (1, 2, 3, 4)] == [2, 4, 8, 16]
    assert worker.backoff(30).total_seconds() == 300


async def test_event_that_keeps_failing_goes_to_dead_letter(client, worker, sessionmaker):
    await post(
        client,
        "/webhooks/stripe",
        stripe_event("evt_orphan", "payment_intent.succeeded", {"id": "pi_none"}),
    )
    now = utcnow()
    for i in range(3):  # webhook_max_attempts=3
        await worker.process_pending(now=now + timedelta(hours=i))
    (ev,) = await rows(sessionmaker, WebhookEvent)
    assert (ev.status, ev.attempts) == ("dead", 3)
    (dead,) = await rows(sessionmaker, DeadLetterEvent)
    assert dead.event_id == "evt_orphan" and "PaymentNotFound" in dead.error
    assert await worker.process_pending(now=now + timedelta(days=1)) == 0  # never retried again

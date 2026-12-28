"""Provider calls run outside the database transaction."""

from datetime import timedelta

import pytest
from sqlalchemy import event, func, select

from conduit.config import Settings
from conduit.errors import OperationInProgress
from conduit.models import Payment, WebhookEvent, utcnow
from conduit.providers.mock import MockProvider
from conduit.services.payments import PaymentService
from conduit.webhooks.events import apply_event
from conduit.webhooks.worker import WebhookWorker


class HookProvider(MockProvider):
    """Runs `during[operation]` while the provider call is in progress."""

    def __init__(self):
        super().__init__()
        self.during = {}
        self.keys: list[str] = []

    async def _run(self, op, payment_id):
        if hook := self.during.pop(op, None):
            await hook(payment_id)
        return await super()._run(op, payment_id)

    async def authorize(self, **kw):
        self.keys.append(kw["idempotency_key"])
        return await super().authorize(**kw)


@pytest.fixture
def provider():
    return HookProvider()


BODY = {"amount": 1000, "currency": "usd"}


async def make(client, key="order-1"):
    r = await client.post("/payments", json=BODY, headers={"Idempotency-Key": key})
    assert r.status_code == 201, r.text
    return r.json()


async def test_create_capture_and_cancel_hold_no_database_connection(
    client, provider, sessionmaker
):
    held, seen = [], {}
    engine = sessionmaker.kw["bind"].sync_engine
    event.listen(engine, "checkout", lambda *a: held.append(1))
    event.listen(engine, "checkin", lambda *a: held.pop() if held else None)

    async def look(_):
        seen[op] = len(held)

    op = "authorize"
    provider.during[op] = look
    first = await make(client)
    op = "capture"
    provider.during[op] = look
    await client.post(f"/payments/{first['id']}/capture")
    second = await make(client, "order-2")
    op = "cancel"
    provider.during[op] = look
    await client.post(f"/payments/{second['id']}/cancel")
    assert seen == {"authorize": 0, "capture": 0, "cancel": 0}


@pytest.mark.parametrize("second", ["capture", "cancel"])
async def test_a_second_operation_waits_its_turn(client, provider, second):
    p = await make(client)
    answers = []

    async def interrupt(pid):
        answers.append((await client.post(f"/payments/{pid}/{second}")).status_code)

    provider.during["capture"] = interrupt
    r = await client.post(f"/payments/{p['id']}/capture")
    assert r.json()["status"] == "captured"
    assert answers == [409]
    assert [op for op, _ in provider.calls] == ["authorize", "capture"]


async def test_a_webhook_waits_for_the_running_call(client, provider, sessionmaker):
    p = await make(client)
    outcomes = []

    async def deliver(_):
        event = {"type": "payment_intent.succeeded", "data": {"object": {"id": p["provider_ref"]}}}
        async with sessionmaker() as s:
            payment = await s.get(Payment, p["id"])
            payment.provider = "stripe"
            await s.commit()
        async with sessionmaker() as s:
            try:
                await apply_event(s, "stripe", event["type"], event, fee_bps=200)
            except Exception as exc:
                outcomes.append(type(exc).__name__)

    provider.during["capture"] = deliver
    r = await client.post(f"/payments/{p['id']}/capture")
    assert r.json()["status"] == "captured"
    assert outcomes == ["OperationInProgress"]


async def test_a_retry_after_a_crash_carries_on_with_the_same_payment(
    client, provider, sessionmaker
):
    async def crash(_):
        raise RuntimeError("process died")

    provider.during["authorize"] = crash
    with pytest.raises(RuntimeError):
        await make(client)
    again = await make(client)
    assert again["status"] == "authorized"
    assert len(set(provider.keys)) == 1 and len(provider.keys) == 2
    async with sessionmaker() as s:
        assert await s.scalar(select(func.count()).select_from(Payment)) == 1


async def test_a_retry_with_a_different_request_is_refused(client, provider):
    async def crash(_):
        raise RuntimeError("process died")

    provider.during["authorize"] = crash
    with pytest.raises(RuntimeError):
        await make(client)
    r = await client.post(
        "/payments",
        json={"amount": 9999, "currency": "usd"},
        headers={"Idempotency-Key": "order-1"},
    )
    assert r.status_code == 422


async def test_an_unknown_authorization_cannot_be_canceled(client, provider):
    async def crash(_):
        raise RuntimeError("process died")

    provider.during["authorize"] = crash
    with pytest.raises(RuntimeError):
        await make(client)
    [stuck] = (await client.get("/payments")).json()["items"]
    assert (await client.post(f"/payments/{stuck['id']}/cancel")).status_code == 409
    await make(client)
    assert (await client.post(f"/payments/{stuck['id']}/cancel")).status_code == 200


async def test_an_overrunning_call_leaves_the_next_ones_mark_alone(sessionmaker):
    provider = HookProvider()
    seen = {}

    async with sessionmaker() as s:
        svc = PaymentService(s, {"mock": provider}, fee_bps=200, operation_timeout=0)
        payment = await svc.create(amount=1000, currency="USD", description=None)
        await s.commit()

        async def take_over(pid):
            async with sessionmaker() as other:
                row = await other.get(Payment, pid)
                row.in_flight = "capture:theirs"
                await other.commit()

        provider.during["capture"] = take_over
        await svc.capture(payment.id)
        await s.commit()

    async with sessionmaker() as s:
        row = await s.get(Payment, payment.id)
        seen = (row.status, row.in_flight)
    assert seen == ("captured", "capture:theirs")


async def test_a_waiting_webhook_does_not_use_up_its_attempts(sessionmaker):
    settings = Settings(webhook_max_attempts=1, provider_operation_timeout_seconds=600)
    async with sessionmaker() as s:
        payment = Payment(
            amount=1000,
            currency="USD",
            status="authorized",
            provider="stripe",
            provider_ref="pi_1",
            in_flight="capture:abc",
            in_flight_at=utcnow() - timedelta(seconds=120),
        )
        event = {"type": "payment_intent.succeeded", "data": {"object": {"id": "pi_1"}}}
        row = WebhookEvent(
            provider="stripe", event_id="evt_1", event_type=event["type"], payload=event
        )
        s.add_all([payment, row])
        await s.commit()
    await WebhookWorker(sessionmaker, settings).process_pending()
    async with sessionmaker() as s:
        row = await s.get(WebhookEvent, row.id)
    assert (row.status, row.attempts) == ("pending", 0)


async def test_a_retry_that_learns_nothing_does_not_fail_the_payment(client, provider):
    async def crash(_):
        raise RuntimeError("process died")

    provider.during["authorize"] = crash
    with pytest.raises(RuntimeError):
        await make(client)
    provider.down = True
    headers = {"Idempotency-Key": "order-1"}
    assert (await client.post("/payments", json=BODY, headers=headers)).status_code == 502
    [p] = (await client.get("/payments")).json()["items"]
    assert p["status"] == "created"
    provider.down = False
    assert (await make(client))["id"] == p["id"]


async def test_an_overtaken_capture_that_failed_decides_nothing(sessionmaker):
    provider = HookProvider()
    async with sessionmaker() as s:
        svc = PaymentService(s, {"mock": provider}, fee_bps=200, operation_timeout=0)
        payment = await svc.create(amount=1000, currency="USD", description=None)
        await s.commit()

        async def cancel_takes_over(pid):
            async with sessionmaker() as other:
                row = await other.get(Payment, pid)
                row.in_flight = "cancel:theirs"
                await other.commit()
            await provider._update(payment.provider_ref, status="canceled")
            provider.failure_rate = 1.0

        provider.during["capture"] = cancel_takes_over
        with pytest.raises(OperationInProgress):
            await svc.capture(payment.id)

    async with sessionmaker() as s:
        row = await s.get(Payment, payment.id)
    assert (row.status, row.in_flight) == ("authorized", "cancel:theirs")

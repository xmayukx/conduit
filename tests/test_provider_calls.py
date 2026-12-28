"""Provider calls run outside the database transaction."""

import pytest
from sqlalchemy import event, func, select

from conduit.models import Payment
from conduit.providers.mock import MockProvider
from conduit.webhooks.events import apply_event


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


async def test_no_database_connection_is_held_during_any_provider_call(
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
    op = "refund"
    provider.during[op] = look
    await client.post(f"/payments/{first['id']}/refund")
    second = await make(client, "order-2")
    op = "cancel"
    provider.during[op] = look
    await client.post(f"/payments/{second['id']}/cancel")
    assert seen == {"authorize": 0, "capture": 0, "refund": 0, "cancel": 0}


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


async def test_two_refunds_cannot_run_at_once(client, provider):
    p = await make(client)
    await client.post(f"/payments/{p['id']}/capture")
    answers = []

    async def interrupt(pid):
        answers.append((await client.post(f"/payments/{pid}/refund")).status_code)

    provider.during["refund"] = interrupt
    r = await client.post(f"/payments/{p['id']}/refund")
    assert (r.json()["refunded_amount"], answers) == (1000, [409])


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

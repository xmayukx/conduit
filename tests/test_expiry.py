"""Closing payments nobody paid, without ever closing one somebody did."""

import asyncio
import itertools
from datetime import UTC, datetime, timedelta

import fakeredis
import httpx
import pytest
from sqlalchemy import select, update

from conduit.config import Settings
from conduit.expiry import PAID_NOTE, ExpirySweeper
from conduit.main import create_app
from conduit.models import LedgerTransaction, OutboxEvent, Payment, PaymentEvent
from conduit.providers.base import ProviderResult
from conduit.providers.mock import MockProvider
from conduit.providers.razorpay import RazorpayProvider

_keys = itertools.count()


class Waiting(MockProvider):
    """Like Razorpay: authorize returns an order and the customer pays later."""

    name = "waiting"

    def __init__(self, state="unpaid"):
        super().__init__()
        self.state = state
        self.asked: list[str] = []
        self.on_ask = None

    async def authorize(self, *, payment_id, amount, currency, idempotency_key):
        return ProviderResult(True, reference=f"order_{next(_keys)}", pending=True)

    async def payment_state(self, *, reference):
        self.asked.append(reference)
        if self.on_ask:
            await self.on_ask(reference)
        if isinstance(self.state, Exception):
            raise self.state
        return self.state


@pytest.fixture
def waiting():
    return Waiting()


@pytest.fixture
async def api(sessionmaker, waiting):
    app = create_app(
        Settings(outbox_publisher_enabled=False, webhook_worker_enabled=False),
        redis=fakeredis.FakeAsyncRedis(decode_responses=True),
        providers={"waiting": waiting},
        sessionmaker=sessionmaker,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def pay(api, currency="inr", provider="waiting"):
    r = await api.post(
        "/payments",
        json={"amount": 5000, "currency": currency, "provider": provider},
        headers={"Idempotency-Key": f"k-{next(_keys)}"},
    )
    assert r.status_code == 201, r.text
    return r.json()["id"]


def sweeper(sessionmaker, providers, *, minutes_later=31, **settings):
    when = datetime.now(UTC) + timedelta(minutes=minutes_later)
    return ExpirySweeper(sessionmaker, providers, Settings(**settings), clock=lambda: when)


async def status_of(sessionmaker, pid):
    async with sessionmaker() as s:
        return (await s.get(Payment, pid)).status


async def notes_of(sessionmaker, pid):
    async with sessionmaker() as s:
        rows = await s.execute(
            select(PaymentEvent.detail)
            .where(PaymentEvent.payment_id == pid)
            .order_by(PaymentEvent.id)
        )
        return [r[0] for r in rows]


# --- the sweep ------------------------------------------------------------------------------


async def test_an_unpaid_payment_past_its_time_is_closed_as_canceled(api, sessionmaker, waiting):
    pid = await pay(api)
    assert await status_of(sessionmaker, pid) == "created"
    result = await sweeper(sessionmaker, {"waiting": waiting}).sweep()
    assert (result.expired, result.paid, result.unknown) == (1, 0, 0)
    assert await status_of(sessionmaker, pid) == "canceled"
    assert (await notes_of(sessionmaker, pid))[-1] == "expired: not paid within 30 minutes"


async def test_closing_goes_through_the_normal_gate_and_moves_no_money(api, sessionmaker, waiting):
    pid = await pay(api)
    await sweeper(sessionmaker, {"waiting": waiting}).sweep()
    async with sessionmaker() as s:
        events = (await s.execute(select(OutboxEvent.event_type))).scalars().all()
        ledger = (await s.execute(select(LedgerTransaction))).scalars().all()
    assert events.count("payment.canceled") == 1  # downstream systems are told
    assert ledger == []  # nothing was ever captured
    r = await api.get(f"/payments/{pid}")
    assert r.json()["status"] == "canceled"


async def test_a_payment_still_inside_its_time_is_left_alone(api, sessionmaker, waiting):
    pid = await pay(api)
    result = await sweeper(sessionmaker, {"waiting": waiting}, minutes_later=5).sweep()
    assert result.expired == 0 and waiting.asked == []  # not even asked
    assert await status_of(sessionmaker, pid) == "created"


async def test_the_time_comes_from_settings(api, sessionmaker, waiting):
    pid = await pay(api)
    s = sweeper(sessionmaker, {"waiting": waiting}, minutes_later=5, payment_expiry_minutes=3)
    assert (await s.sweep()).expired == 1
    assert await status_of(sessionmaker, pid) == "canceled"


async def test_a_payment_that_was_paid_is_never_closed_and_is_noted_once(
    api, sessionmaker, waiting
):
    waiting.state = "paid"
    pid = await pay(api)
    job = sweeper(sessionmaker, {"waiting": waiting})
    first = await job.sweep()
    second = await job.sweep()
    assert (first.paid, first.expired, second.paid) == (1, 0, 0)  # second time it is skipped
    assert await status_of(sessionmaker, pid) == "created"
    assert (await notes_of(sessionmaker, pid)).count(PAID_NOTE) == 1
    assert len(waiting.asked) == 1  # and the provider is not asked again every minute


async def test_when_the_provider_cannot_say_nothing_changes(api, sessionmaker, waiting):
    waiting.state = "unknown"
    pid = await pay(api)
    result = await sweeper(sessionmaker, {"waiting": waiting}).sweep()
    assert (result.unknown, result.expired) == (1, 0)
    assert await status_of(sessionmaker, pid) == "created"
    assert PAID_NOTE not in await notes_of(sessionmaker, pid)
    waiting.state = "unpaid"  # and next time it can say, it is closed
    assert (await sweeper(sessionmaker, {"waiting": waiting}).sweep()).expired == 1


async def test_a_provider_that_raises_does_not_stop_the_sweep(api, sessionmaker, waiting):
    waiting.state = RuntimeError("boom")
    pid = await pay(api)
    result = await sweeper(sessionmaker, {"waiting": waiting}).sweep()
    assert (result.unknown, result.expired) == (1, 0)
    assert await status_of(sessionmaker, pid) == "created"


async def test_a_payment_whose_provider_is_gone_is_left_alone(api, sessionmaker, waiting):
    pid = await pay(api)
    result = await sweeper(sessionmaker, {}).sweep()
    assert (result.unknown, result.expired) == (1, 0)
    assert await status_of(sessionmaker, pid) == "created"


async def test_a_provider_with_nothing_to_say_is_left_alone(api, sessionmaker, waiting):
    pid = await pay(api)
    plain = MockProvider()  # the default payment_state: "unknown"
    plain.name = "waiting"
    assert (await sweeper(sessionmaker, {"waiting": plain}).sweep()).expired == 0
    assert await status_of(sessionmaker, pid) == "created"


async def test_payments_in_any_other_state_are_not_swept(api, sessionmaker, waiting):
    done = await api.post(
        "/payments",
        json={"amount": 500, "currency": "usd"},
        headers={"Idempotency-Key": f"k-{next(_keys)}"},
    )  # mock authorizes at once
    pid = done.json()["id"]
    await api.post(f"/payments/{pid}/capture")
    result = await sweeper(sessionmaker, {"waiting": waiting}).sweep()
    assert (result.expired, result.paid, result.unknown) == (0, 0, 0)
    assert await status_of(sessionmaker, pid) == "captured"


async def test_if_the_payment_moved_while_we_asked_it_is_not_closed(api, sessionmaker, waiting):
    pid = await pay(api)

    async def customer_pays_meanwhile(reference):
        async with sessionmaker() as s:
            await s.execute(update(Payment).where(Payment.id == pid).values(status="authorized"))
            await s.commit()

    waiting.on_ask = customer_pays_meanwhile
    result = await sweeper(sessionmaker, {"waiting": waiting}).sweep()
    assert result.expired == 0
    assert await status_of(sessionmaker, pid) == "authorized"


async def test_if_the_reference_changed_while_we_asked_it_is_not_closed(api, sessionmaker, waiting):
    pid = await pay(api)

    async def webhook_swaps_the_reference(reference):
        async with sessionmaker() as s:
            await s.execute(update(Payment).where(Payment.id == pid).values(provider_ref="pay_new"))
            await s.commit()

    waiting.on_ask = webhook_swaps_the_reference
    assert (await sweeper(sessionmaker, {"waiting": waiting}).sweep()).expired == 0
    assert await status_of(sessionmaker, pid) == "created"


async def test_if_the_payment_moved_while_we_asked_it_is_not_noted_as_paid(
    api, sessionmaker, waiting
):
    waiting.state = "paid"
    pid = await pay(api)

    async def webhook_arrives_meanwhile(reference):
        async with sessionmaker() as s:
            await s.execute(update(Payment).where(Payment.id == pid).values(status="authorized"))
            await s.commit()

    waiting.on_ask = webhook_arrives_meanwhile
    result = await sweeper(sessionmaker, {"waiting": waiting}).sweep()
    assert result.paid == 0
    assert PAID_NOTE not in await notes_of(sessionmaker, pid)


async def test_one_sweep_handles_a_batch_oldest_first(api, sessionmaker, waiting):
    ids = [await pay(api) for _ in range(5)]
    job = sweeper(sessionmaker, {"waiting": waiting}, expiry_batch_size=3)
    assert (await job.sweep()).expired == 3
    assert (await job.sweep()).expired == 2
    assert [await status_of(sessionmaker, i) for i in ids] == ["canceled"] * 5


async def test_sweeping_twice_changes_nothing_the_second_time(api, sessionmaker, waiting):
    await pay(api)
    job = sweeper(sessionmaker, {"waiting": waiting})
    assert (await job.sweep()).expired == 1
    again = await job.sweep()
    assert (again.expired, again.paid, again.unknown) == (0, 0, 0)


async def test_the_background_loop_closes_payments_and_survives_a_failed_sweep(
    api, sessionmaker, waiting, monkeypatch
):
    pid = await pay(api)
    job = sweeper(sessionmaker, {"waiting": waiting}, expiry_poll_seconds=0.01)
    real, calls = job.sweep, {"n": 0}

    async def flaky():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database hiccup")
        return await real()

    monkeypatch.setattr(job, "sweep", flaky)
    task = asyncio.create_task(job.run_forever())
    try:
        for _ in range(200):
            if await status_of(sessionmaker, pid) == "canceled":
                break
            await asyncio.sleep(0.01)
    finally:
        task.cancel()
    assert await status_of(sessionmaker, pid) == "canceled"
    assert calls["n"] >= 2


# --- Razorpay's answer ------------------------------------------------------------------------


def razorpay_with(items=None, status=200):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        return httpx.Response(status, json={"items": items or []})

    return RazorpayProvider("rzp_test_x", "s", transport=httpx.MockTransport(handler)), seen


@pytest.mark.parametrize(
    "attempts,expected",
    [
        ([], "unpaid"),
        ([{"status": "failed"}], "unpaid"),
        ([{"status": "failed"}, {"status": "failed"}], "unpaid"),
        ([{"status": "authorized"}], "paid"),
        ([{"status": "captured"}], "paid"),
        ([{"status": "refunded"}], "paid"),
        ([{"status": "failed"}, {"status": "captured"}], "paid"),
        ([{"status": "created"}], "unknown"),  # an attempt is still open
        ([{"status": "failed"}, {"status": "created"}], "unknown"),
    ],
)
async def test_razorpay_says_unpaid_only_when_every_attempt_has_failed(attempts, expected):
    provider, seen = razorpay_with(attempts)
    assert await provider.payment_state(reference="order_1") == expected
    assert seen == ["/v1/orders/order_1/payments"]


@pytest.mark.parametrize("status", [401, 404, 429, 500, 503])
async def test_razorpay_errors_never_become_unpaid(status):
    provider, _ = razorpay_with([], status=status)
    assert await provider.payment_state(reference="order_1") == "unknown"


async def test_razorpay_answering_with_something_odd_is_unknown_not_a_crash():
    def odd(request):
        return httpx.Response(200, json=[])  # a list, not the object we expect

    provider = RazorpayProvider("rzp_test_x", "s", transport=httpx.MockTransport(odd))
    assert await provider.payment_state(reference="order_1") == "unknown"


async def test_razorpay_unreachable_is_unknown():
    def down(request):
        raise httpx.ConnectError("no route")

    provider = RazorpayProvider("rzp_test_x", "s", transport=httpx.MockTransport(down))
    assert await provider.payment_state(reference="order_1") == "unknown"


async def test_razorpay_is_not_asked_about_a_payment_id():
    provider, seen = razorpay_with([])
    assert await provider.payment_state(reference="pay_123") == "unknown"
    assert seen == []

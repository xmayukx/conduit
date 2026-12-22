import importlib.util
import itertools
import json
import os
from pathlib import Path

import fakeredis
import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from conduit import ledger
from conduit.config import Settings
from conduit.main import create_app
from conduit.models import LedgerEntry, LedgerTransaction, OutboxEvent
from conduit.outbox import OutboxPublisher
from conduit.providers.mock import MockProvider
from conduit.webhooks.events import apply_event

_keys = itertools.count()


def hdr():
    return {"Idempotency-Key": f"k{next(_keys)}"}


async def new_payment(client, amount=12999, currency="usd"):
    r = await client.post("/payments", json={"amount": amount, "currency": currency}, headers=hdr())
    assert r.status_code == 201, r.text
    return r.json()


async def ledger_of(client, payment_id):
    r = await client.get(f"/payments/{payment_id}/ledger")
    assert r.status_code == 200, r.text
    return r.json()


def lines(tx):
    return [(e["account"], e["side"], e["amount"]) for e in tx["entries"]]


async def count(sessionmaker, model):
    async with sessionmaker() as s:
        return len((await s.execute(select(model))).scalars().all())


# ---- the ledger follows the payment ----


async def test_nothing_is_written_before_money_moves(client, sessionmaker):
    p = await new_payment(client)
    assert p["status"] == "authorized"
    body = await ledger_of(client, p["id"])
    assert body["transactions"] == [] and body["totals"] == []


async def test_capture_writes_one_balanced_transaction_with_the_fee(client):
    p = await new_payment(client, 12999)
    await client.post(f"/payments/{p['id']}/capture")
    body = await ledger_of(client, p["id"])
    (tx,) = body["transactions"]
    assert tx["kind"] == "capture"
    assert lines(tx) == [
        ("provider_clearing", "debit", 12999),
        ("merchant_balance", "credit", 12740),
        ("provider_fees", "credit", 259),
    ]
    assert body["currency"] == "USD"


async def test_refunds_write_their_own_transactions(client):
    p = await new_payment(client, 10000)
    await client.post(f"/payments/{p['id']}/capture")
    r1 = await client.post(f"/payments/{p['id']}/refund", json={"amount": 3000}, headers=hdr())
    r2 = await client.post(f"/payments/{p['id']}/refund", headers=hdr())  # the rest, 7000
    assert (r1.json()["status"], r2.json()["status"]) == ("partially_refunded", "refunded")

    body = await ledger_of(client, p["id"])
    assert [tx["kind"] for tx in body["transactions"]] == ["capture", "refund", "refund"]
    assert lines(body["transactions"][1]) == [
        ("merchant_balance", "debit", 3000),
        ("provider_clearing", "credit", 3000),
    ]
    assert lines(body["transactions"][2])[0] == ("merchant_balance", "debit", 7000)

    totals = {t["account"]: (t["debit"], t["credit"]) for t in body["totals"]}
    assert totals["provider_clearing"] == (10000, 10000)  # all of it went back
    assert totals["provider_fees"] == (0, 200)  # the fee is kept
    # What the merchant ends with is minus the fee: 9800 in, 10000 out.
    assert totals["merchant_balance"] == (10000, 9800)


async def test_cancel_and_decline_write_no_money_lines(client, provider, sessionmaker):
    p = await new_payment(client)
    await client.post(f"/payments/{p['id']}/cancel")
    provider.failure_rate = 1.0
    r = await client.post(
        "/payments", json={"amount": 500, "currency": "usd"}, headers=hdr()
    )  # declined
    assert r.json()["status"] == "failed"
    assert await count(sessionmaker, LedgerTransaction) == 0


async def test_a_repeated_capture_does_not_write_twice(client, sessionmaker):
    p = await new_payment(client)
    assert (await client.post(f"/payments/{p['id']}/capture")).status_code == 200
    for _ in range(3):
        assert (await client.post(f"/payments/{p['id']}/capture")).status_code == 409
    assert await count(sessionmaker, LedgerTransaction) == 1


async def test_a_refused_refund_leaves_no_ledger_or_outbox_trace(client, provider, sessionmaker):
    p = await new_payment(client)
    await client.post(f"/payments/{p['id']}/capture")
    before = (await count(sessionmaker, LedgerEntry), await count(sessionmaker, OutboxEvent))
    provider.failure_rate = 1.0
    r = await client.post(f"/payments/{p['id']}/refund", json={"amount": 100}, headers=hdr())
    assert r.status_code == 502
    after = (await count(sessionmaker, LedgerEntry), await count(sessionmaker, OutboxEvent))
    assert after == before
    assert (await client.get(f"/payments/{p['id']}")).json()["status"] == "captured"


async def test_refund_more_than_is_left_is_refused_and_writes_nothing(client, sessionmaker):
    p = await new_payment(client, 1000)
    await client.post(f"/payments/{p['id']}/capture")
    r = await client.post(f"/payments/{p['id']}/refund", json={"amount": 1001}, headers=hdr())
    assert r.status_code == 422
    assert await count(sessionmaker, LedgerTransaction) == 1


async def test_currencies_never_mix(client, sessionmaker):
    usd = await new_payment(client, 10000, "usd")
    inr = await new_payment(client, 50000, "inr")
    for p in (usd, inr):
        await client.post(f"/payments/{p['id']}/capture")
    async with sessionmaker() as s:
        totals = await ledger.account_totals(s)
    by_currency = {}
    for (currency, _account), t in totals.items():
        d = by_currency.setdefault(currency, [0, 0])
        d[0] += t["debit"]
        d[1] += t["credit"]
    assert by_currency == {"USD": [10000, 10000], "INR": [50000, 50000]}
    assert totals[("USD", "provider_clearing")]["debit"] == 10000
    assert totals[("INR", "provider_clearing")]["debit"] == 50000


async def test_ledger_of_unknown_payment_is_404(client):
    assert (await client.get("/payments/pay_nope/ledger")).status_code == 404


async def test_fee_rate_comes_from_settings(sessionmaker):
    app = create_app(
        Settings(fee_basis_points=0, outbox_publisher_enabled=False),
        redis=fakeredis.FakeAsyncRedis(decode_responses=True),
        provider=MockProvider(),
        sessionmaker=sessionmaker,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        p = await new_payment(c, 1000)
        await c.post(f"/payments/{p['id']}/capture")
        (tx,) = (await ledger_of(c, p["id"]))["transactions"]
    assert lines(tx) == [
        ("provider_clearing", "debit", 1000),
        ("merchant_balance", "credit", 1000),
    ]


# ---- webhooks go through the same door ----


class FakeStripe(MockProvider):
    name = "stripe"


async def test_replayed_webhooks_do_not_double_post(sessionmaker):
    app = create_app(
        Settings(outbox_publisher_enabled=False, webhook_worker_enabled=False),
        redis=fakeredis.FakeAsyncRedis(decode_responses=True),
        providers={"stripe": FakeStripe()},
        sessionmaker=sessionmaker,
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(
            "/payments",
            json={"amount": 5000, "currency": "usd", "provider": "stripe"},
            headers=hdr(),
        )
        p = r.json()
        ref = p["provider_ref"]

        captured = {"type": "payment_intent.succeeded", "data": {"object": {"id": ref}}}
        refunded = {
            "type": "charge.refunded",
            "data": {"object": {"payment_intent": ref, "amount_refunded": 2000}},
        }
        for _ in range(5):
            async with sessionmaker() as s:
                await apply_event(s, "stripe", "payment_intent.succeeded", captured, fee_bps=200)
                await s.commit()
            async with sessionmaker() as s:
                await apply_event(s, "stripe", "charge.refunded", refunded, fee_bps=200)
                await s.commit()

        body = await ledger_of(c, p["id"])
    assert [tx["kind"] for tx in body["transactions"]] == ["capture", "refund"]
    assert lines(body["transactions"][1])[0] == ("merchant_balance", "debit", 2000)


# ---- the outbox ----


async def events_of(sessionmaker, payment_id):
    async with sessionmaker() as s:
        rows = (
            (
                await s.execute(
                    select(OutboxEvent)
                    .where(OutboxEvent.payment_id == payment_id)
                    .order_by(OutboxEvent.id)
                )
            )
            .scalars()
            .all()
        )
    return [(r.event_type, r.payload) for r in rows]


async def test_each_state_change_saves_exactly_one_outbox_message(client, sessionmaker):
    p = await new_payment(client, 10000)
    await client.post(f"/payments/{p['id']}/capture")
    await client.post(f"/payments/{p['id']}/refund", json={"amount": 4000}, headers=hdr())
    await client.post(f"/payments/{p['id']}/refund", headers=hdr())
    events = await events_of(sessionmaker, p["id"])
    assert [e[0] for e in events] == [
        "payment.authorized",
        "payment.captured",
        "payment.partially_refunded",
        "payment.refunded",
    ]
    last = events[-1][1]
    assert last["refund_amount"] == 6000 and last["refunded_amount"] == 10000
    assert last["currency"] == "USD" and last["previous_status"] == "partially_refunded"


async def test_failed_payment_saves_a_failed_message(client, provider, sessionmaker):
    provider.failure_rate = 1.0
    p = await new_payment(client)
    assert [e[0] for e in await events_of(sessionmaker, p["id"])] == ["payment.failed"]


@pytest.fixture
def stream_redis():
    return fakeredis.FakeAsyncRedis(decode_responses=True)


async def test_publisher_sends_each_message_once_in_order(client, sessionmaker, stream_redis):
    p = await new_payment(client)
    await client.post(f"/payments/{p['id']}/capture")
    publisher = OutboxPublisher(sessionmaker, stream_redis, Settings())

    assert await publisher.publish_pending() == 2
    assert await publisher.publish_pending() == 0  # nothing left, nothing resent

    sent = await stream_redis.xrange("conduit.events")
    assert [fields["type"] for _id, fields in sent] == ["payment.authorized", "payment.captured"]
    assert all(fields["payment_id"] == p["id"] for _id, fields in sent)
    assert json.loads(sent[1][1]["payload"])["status"] == "captured"
    ids = [int(fields["id"]) for _id, fields in sent]
    assert ids == sorted(ids) and len(set(ids)) == 2  # the outbox id lets readers dedupe


async def test_publisher_keeps_messages_when_redis_is_down(client, sessionmaker):
    class DownRedis:
        async def xadd(self, *a, **k):
            raise ConnectionError("redis is down")

    p = await new_payment(client)
    await client.post(f"/payments/{p['id']}/capture")
    assert await OutboxPublisher(sessionmaker, DownRedis(), Settings()).publish_pending() == 0

    async with sessionmaker() as s:
        rows = (await s.execute(select(OutboxEvent).order_by(OutboxEvent.id))).scalars().all()
    assert all(r.published_at is None for r in rows)
    assert rows[0].attempts == 1 and "redis is down" in rows[0].last_error
    assert rows[1].attempts == 0  # order is kept: it stopped at the first failure

    # Redis comes back: everything goes out, in order.
    back = fakeredis.FakeAsyncRedis(decode_responses=True)
    assert await OutboxPublisher(sessionmaker, back, Settings()).publish_pending() == 2
    sent = await back.xrange("conduit.events")
    assert [f["type"] for _i, f in sent] == ["payment.authorized", "payment.captured"]


# ---- Postgres only: the database itself keeps the ledger append-only ----


def _migration():
    path = Path(__file__).parent.parent / "migrations/versions/0003_ledger_and_outbox.py"
    spec = importlib.util.spec_from_file_location("migration_0003", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.skipif(
    "postgresql" not in os.environ.get("TEST_DATABASE_URL", ""), reason="needs Postgres"
)
async def test_postgres_refuses_to_change_or_delete_ledger_rows(client, sessionmaker):
    migration = _migration()
    async with sessionmaker() as s:
        # CI migrates the same database first, which leaves the function behind
        # even after the tables are dropped. Start from a clean slate.
        await s.execute(text("DROP FUNCTION IF EXISTS ledger_append_only() CASCADE"))
        for statement in migration.APPEND_ONLY_UP:
            await s.execute(text(statement))
        await s.commit()
    try:
        p = await new_payment(client)
        await client.post(f"/payments/{p['id']}/capture")
        for sql in ("UPDATE ledger_entries SET amount = 1", "DELETE FROM ledger_entries"):
            async with sessionmaker() as s:
                with pytest.raises(DBAPIError, match="append-only"):
                    await s.execute(text(sql))
                await s.rollback()
    finally:
        async with sessionmaker() as s:
            for statement in migration.APPEND_ONLY_DOWN:
                await s.execute(text(statement))
            await s.commit()

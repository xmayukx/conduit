import asyncio

from conduit.models import IdempotencyKey, Payment

BODY = {"amount": 5000, "currency": "USD"}


async def test_missing_key_rejected(client):
    assert (await client.post("/payments", json=BODY)).status_code == 422


async def test_same_key_same_body_replays(client, provider, count_rows):
    h = {"Idempotency-Key": "order-1"}
    a = await client.post("/payments", json=BODY, headers=h)
    b = await client.post("/payments", json=BODY, headers=h)
    assert (a.status_code, b.status_code) == (201, 201)
    assert a.json() == b.json()
    assert "idempotent-replayed" not in a.headers
    assert b.headers["idempotent-replayed"] == "true"
    assert await count_rows(Payment) == 1
    assert [op for op, _ in provider.calls].count("authorize") == 1


async def test_key_order_of_json_fields_does_not_matter(client):
    h = {"Idempotency-Key": "order-2"}
    a = await client.post("/payments", json={"amount": 5000, "currency": "USD"}, headers=h)
    b = await client.post("/payments", json={"currency": "USD", "amount": 5000}, headers=h)
    assert a.json()["id"] == b.json()["id"]


async def test_same_key_different_body_is_422(client, count_rows):
    h = {"Idempotency-Key": "order-3"}
    await client.post("/payments", json=BODY, headers=h)
    r = await client.post("/payments", json={**BODY, "amount": 9999}, headers=h)
    assert r.status_code == 422
    assert r.json()["error"] == "IdempotencyMismatch"
    assert await count_rows(Payment) == 1


async def test_different_keys_make_different_payments(client, count_rows):
    for i in range(3):
        await client.post("/payments", json=BODY, headers={"Idempotency-Key": f"d-{i}"})
    assert await count_rows(Payment) == 3


async def test_50_parallel_identical_requests_create_one_payment(client, provider, count_rows):
    provider.latency_ms = 30  # widen the race window
    h = {"Idempotency-Key": "race-1"}
    rs = await asyncio.gather(*[client.post("/payments", json=BODY, headers=h) for _ in range(50)])
    assert {r.status_code for r in rs} == {201}
    assert len({r.json()["id"] for r in rs}) == 1
    assert sum(r.headers.get("idempotent-replayed") == "true" for r in rs) == 49
    assert await count_rows(Payment) == 1
    assert await count_rows(IdempotencyKey) == 1
    assert [op for op, _ in provider.calls].count("authorize") == 1


async def test_business_errors_are_not_saved_so_retry_works(client, count_rows):
    p = (await client.post("/payments", json=BODY, headers={"Idempotency-Key": "p"})).json()
    h = {"Idempotency-Key": "refund-1"}
    assert (await client.post(f"/payments/{p['id']}/refund", headers=h)).status_code == 409
    await client.post(f"/payments/{p['id']}/capture")
    r = await client.post(f"/payments/{p['id']}/refund", headers=h)  # same key, now legal
    assert r.status_code == 200 and r.json()["status"] == "refunded"


async def test_refund_with_key_is_applied_once(client):
    p = (await client.post("/payments", json=BODY, headers={"Idempotency-Key": "q"})).json()
    await client.post(f"/payments/{p['id']}/capture")
    h = {"Idempotency-Key": "refund-2"}
    rs = await asyncio.gather(
        *[
            client.post(f"/payments/{p['id']}/refund", json={"amount": 100}, headers=h)
            for _ in range(10)
        ]
    )
    assert {r.status_code for r in rs} == {200}
    got = (await client.get(f"/payments/{p['id']}")).json()
    assert got["refunded_amount"] == 100

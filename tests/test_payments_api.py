import itertools

import pytest

from conduit.providers.base import ProviderResult
from conduit.providers.mock import MockProvider

_n = itertools.count()


def key() -> dict:
    return {"Idempotency-Key": f"k-{next(_n)}"}


async def create(client, amount=12999, currency="usd"):
    r = await client.post("/payments", json={"amount": amount, "currency": currency}, headers=key())
    assert r.status_code == 201, r.text
    return r.json()


async def test_create_authorizes(client):
    p = await create(client)
    assert p["status"] == "authorized"
    assert p["currency"] == "USD"
    assert p["provider"] == "mock" and p["provider_ref"]


async def test_get_returns_timeline(client):
    p = await create(client)
    r = await client.get(f"/payments/{p['id']}")
    assert r.status_code == 200
    assert [e["to_status"] for e in r.json()["events"]] == ["created", "authorized"]


async def test_get_unknown_is_404(client):
    assert (await client.get("/payments/pay_nope")).status_code == 404


async def test_capture_then_partial_then_full_refund(client):
    p = await create(client, amount=1000)
    r = await client.post(f"/payments/{p['id']}/capture")
    assert r.json()["status"] == "captured"
    r = await client.post(f"/payments/{p['id']}/refund", json={"amount": 400})
    assert (r.json()["status"], r.json()["refunded_amount"]) == ("partially_refunded", 400)
    r = await client.post(f"/payments/{p['id']}/refund")  # no body: refund the rest
    assert (r.json()["status"], r.json()["refunded_amount"]) == ("refunded", 1000)


async def test_refund_before_capture_rejected_before_provider_call(client, provider):
    p = await create(client)
    r = await client.post(f"/payments/{p['id']}/refund")
    assert r.status_code == 409
    assert ("refund", p["id"]) not in provider.calls


async def test_over_refund_rejected(client):
    p = await create(client, amount=500)
    await client.post(f"/payments/{p['id']}/capture")
    r = await client.post(f"/payments/{p['id']}/refund", json={"amount": 501})
    assert r.status_code == 422


async def test_cancel_then_capture_rejected(client):
    p = await create(client)
    assert (await client.post(f"/payments/{p['id']}/cancel")).json()["status"] == "canceled"
    assert (await client.post(f"/payments/{p['id']}/capture")).status_code == 409


async def test_cancel_after_capture_rejected(client):
    p = await create(client)
    await client.post(f"/payments/{p['id']}/capture")
    assert (await client.post(f"/payments/{p['id']}/cancel")).status_code == 409


async def test_provider_decline_marks_failed(client, provider):
    provider.failure_rate = 1.0
    p = await create(client)
    assert p["status"] == "failed"
    assert (await client.post(f"/payments/{p['id']}/capture")).status_code == 409


@pytest.mark.parametrize(
    "body",
    [
        {"amount": 0, "currency": "USD"},
        {"amount": -5, "currency": "USD"},
        {"amount": 10.5, "currency": "USD"},
        {"amount": 100, "currency": "US"},
        {"amount": 100, "currency": "12$"},
        {"currency": "USD"},
    ],
)
async def test_validation(client, body):
    r = await client.post("/payments", json=body, headers=key())
    assert r.status_code == 422


async def test_health(client):
    assert (await client.get("/healthz")).json() == {"status": "ok"}
    assert (await client.get("/readyz")).status_code == 200


@pytest.mark.parametrize("code", ["EUR", "gbp", "XYZ"])
async def test_unsupported_currency_is_rejected_with_a_clear_message(client, code):
    r = await client.post("/payments", json={"amount": 100, "currency": code}, headers=key())
    assert r.status_code == 422
    assert "INR, USD" in r.text


@pytest.mark.parametrize("code,expected", [("inr", "INR"), ("USD", "USD")])
async def test_supported_currencies_are_accepted_in_any_case(client, code, expected):
    p = await create(client, currency=code)
    assert p["currency"] == expected


class CaptureTroubleProvider(MockProvider):
    """Takes the money, but the first `lost` capture replies never arrive."""

    def __init__(self, lost: int):
        super().__init__()
        self.lost = lost
        self.keys: list[str] = []

    async def capture(self, **kw):
        self.keys.append(kw["idempotency_key"])
        result = await super().capture(**kw)
        if self.lost:
            self.lost -= 1
            return ProviderResult(False, error_code="timeout", soft=True, ambiguous=True)
        return result


@pytest.mark.parametrize("provider", [CaptureTroubleProvider(lost=1)])
async def test_a_lost_capture_reply_is_settled_with_the_same_key(client, provider):
    p = await create(client)
    r = await client.post(f"/payments/{p['id']}/capture")
    assert r.json()["status"] == "captured"
    assert len(provider.keys) == 2 and len(set(provider.keys)) == 1


@pytest.mark.parametrize("provider", [CaptureTroubleProvider(lost=2)])
async def test_when_every_reply_is_lost_the_provider_is_asked(client, provider):
    p = await create(client)
    assert (await client.post(f"/payments/{p['id']}/capture")).json()["status"] == "captured"


class SilentProvider(CaptureTroubleProvider):
    """Loses the replies and cannot say what happened either."""

    async def capture_state(self, *, reference):
        return "unknown"


@pytest.mark.parametrize("provider", [SilentProvider(lost=2)])
async def test_an_unconfirmed_capture_never_fails_the_payment(client, provider):
    p = await create(client)
    headers = {"Idempotency-Key": "capture-1"}
    r = await client.post(f"/payments/{p['id']}/capture", headers=headers)
    assert r.status_code == 502
    assert "not confirmed" in r.json()["detail"]
    assert (await client.get(f"/payments/{p['id']}")).json()["status"] == "authorized"
    assert (await client.get(f"/payments/{p['id']}/ledger")).json()["transactions"] == []
    # The same request again is not replayed from the failure: it really captures.
    r = await client.post(f"/payments/{p['id']}/capture", headers=headers)
    assert r.json()["status"] == "captured"
    assert len(set(provider.keys)) == 1


class RefusingProvider(MockProvider):
    """Answers every capture with a refusal, after doing `then` to the money."""

    def __init__(self, then: str):
        super().__init__()
        self.then = then

    async def capture(self, *, reference, **kw):
        await self._update(reference, status=self.then)
        return ProviderResult(False, error_code="refused")


@pytest.mark.parametrize(
    ("provider", "code", "status"),
    [
        (RefusingProvider("captured"), 200, "captured"),  # "already captured"
        (RefusingProvider("authorized"), 502, "authorized"),  # bad key, still in progress
        (RefusingProvider("canceled"), 200, "failed"),  # the hold expired
    ],
)
async def test_a_refused_capture_is_judged_by_where_the_money_is(client, provider, code, status):
    p = await create(client)
    assert (await client.post(f"/payments/{p['id']}/capture")).status_code == code
    assert (await client.get(f"/payments/{p['id']}")).json()["status"] == status
    ledger = (await client.get(f"/payments/{p['id']}/ledger")).json()
    assert len(ledger["transactions"]) == (1 if status == "captured" else 0)

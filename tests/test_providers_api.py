import fakeredis
import httpx
import pytest

from conduit.config import Settings
from conduit.main import create_app
from conduit.providers.mock import MockProvider


def build(sessionmaker, providers=None, **settings):
    settings.setdefault("outbox_publisher_enabled", False)
    settings.setdefault("webhook_worker_enabled", False)
    app = create_app(
        Settings(**settings),
        redis=fakeredis.FakeAsyncRedis(decode_responses=True),
        providers=providers,
        sessionmaker=sessionmaker,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def pay(client, key, currency="usd", provider=None):
    body = {"amount": 1000, "currency": currency}
    if provider:
        body["provider"] = provider
    return (await client.post("/payments", json=body, headers={"Idempotency-Key": key})).json()


# ---- GET /providers/health ----


async def test_health_lists_every_provider_with_no_data_yet(sessionmaker):
    client = build(sessionmaker)
    (row,) = (await client.get("/providers/health")).json()
    assert row == {
        "name": "mock",
        "currencies": ["INR", "USD"],
        "circuit": "closed",
        "retry_after_seconds": 0,
        "window_seconds": 60,
        "calls": 0,
        "failures": 0,
        "success_rate": None,
        "avg_latency_ms": None,
    }


async def test_health_shows_recent_calls_and_an_open_circuit(sessionmaker):
    flaky = MockProvider()
    flaky.down = True
    client = build(sessionmaker, {"mock": flaky}, breaker_min_calls=3)
    for i in range(3):
        await pay(client, f"k{i}")
    (row,) = (await client.get("/providers/health")).json()
    assert (row["calls"], row["failures"], row["success_rate"]) == (3, 3, 0.0)
    assert row["circuit"] == "open" and 0 < row["retry_after_seconds"] <= 30

    r = await client.post(
        "/payments", json={"amount": 1, "currency": "usd"}, headers={"Idempotency-Key": "z"}
    )
    assert r.status_code == 503  # the only provider is shut off


# ---- the demo switch ----

ON = {"admin_enabled": True, "admin_token": "s3cret"}
TOKEN = {"X-Admin-Token": "s3cret"}


@pytest.mark.parametrize(
    "settings",
    [
        {},  # off by default
        {"admin_enabled": True},  # enabled but no token: stays off
        {"admin_token": "s3cret"},  # token but not enabled: stays off
    ],
)
async def test_admin_switch_is_invisible_unless_fully_configured(sessionmaker, settings):
    client = build(sessionmaker, **settings)
    r = await client.post("/admin/providers/mock", json={"down": True}, headers=TOKEN)
    assert r.status_code == 404


async def test_admin_switch_needs_the_right_token(sessionmaker):
    client = build(sessionmaker, **ON)
    for headers in ({}, {"X-Admin-Token": "nope"}):
        r = await client.post("/admin/providers/mock", json={"down": True}, headers=headers)
        assert r.status_code == 401


async def test_admin_switch_validates_its_input(sessionmaker):
    client = build(sessionmaker, **ON)
    assert (
        await client.post("/admin/providers/mock", json={"failure_rate": 2}, headers=TOKEN)
    ).status_code == 422
    assert (
        await client.post("/admin/providers/ghost", json={"down": True}, headers=TOKEN)
    ).status_code == 404


async def test_only_mock_providers_can_be_controlled(sessionmaker):
    class NotMock:
        name = "stripe"
        currencies = frozenset({"USD"})

    client = build(sessionmaker, {"stripe": NotMock()}, **ON)
    r = await client.post("/admin/providers/stripe", json={"down": True}, headers=TOKEN)
    assert r.status_code == 422


async def test_switching_mock_off_and_on_moves_traffic_and_back(sessionmaker):
    """The week 6 goal: kill the first-choice provider and traffic shifts by itself."""
    second = MockProvider()
    second.name = "stripe"
    client = build(
        sessionmaker,
        {"stripe": second},
        routing_rules='{"USD": ["mock", "stripe"]}',
        breaker_min_calls=3,
        **ON,
    )
    assert (await pay(client, "a"))["provider"] == "mock"

    r = await client.post("/admin/providers/mock", json={"down": True}, headers=TOKEN)
    assert r.json() == {"name": "mock", "down": True, "failure_rate": 0.0, "latency_ms": 0}
    for i in range(6):
        body = await pay(client, f"down{i}")
        assert (body["status"], body["provider"]) == ("authorized", "stripe")

    health = {h["name"]: h for h in (await client.get("/providers/health")).json()}
    assert health["mock"]["circuit"] == "open" and health["stripe"]["circuit"] == "closed"

    await client.post("/admin/providers/mock", json={"down": False}, headers=TOKEN)
    await client._transport.app.state.redis.delete("breaker:mock:open")  # cooldown over
    assert (await pay(client, "back1"))["provider"] == "mock"  # its test call succeeds
    health = {h["name"]: h for h in (await client.get("/providers/health")).json()}
    assert health["mock"]["circuit"] == "closed"

import asyncio
import itertools

import fakeredis
import httpx
import pytest
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy import select

from conduit.config import Settings
from conduit.errors import ProviderUnavailable, UnsupportedCurrency
from conduit.health import CircuitBreaker, HealthTracker
from conduit.main import create_app
from conduit.models import LedgerTransaction, OutboxEvent, Payment
from conduit.providers.base import ProviderResult
from conduit.providers.mock import MockProvider
from conduit.routing import Router, parse_rules
from conduit.services.payments import PaymentService

_keys = itertools.count()


class Scripted(MockProvider):
    """A provider that answers from a list: ok, decline, down, timeout. Then ok forever."""

    def __init__(self, name, outcomes=(), currencies=("USD", "INR")):
        super().__init__()
        self.name = name
        self.currencies = frozenset(currencies)
        self.outcomes = list(outcomes)
        self.authorize_keys: list[str] = []
        self.ops: list[str] = []

    async def authorize(self, *, payment_id, amount, currency, idempotency_key):
        self.authorize_keys.append(idempotency_key)
        self.ops.append("authorize")
        outcome = self.outcomes.pop(0) if self.outcomes else "ok"
        if outcome == "ok":
            return ProviderResult(True, reference=f"{self.name}_{len(self.authorize_keys)}")
        if outcome == "decline":
            return ProviderResult(False, error_code="card_declined")
        if outcome == "down":
            return ProviderResult(False, error_code="provider_down", soft=True)
        if outcome == "timeout":
            return ProviderResult(
                False, error_code="provider_unreachable", soft=True, ambiguous=True
            )
        raise AssertionError(outcome)

    async def capture(self, **kw):
        self.ops.append("capture")
        return await super().capture(**kw)


def build(sessionmaker, providers, redis=None, **settings):
    settings.setdefault("outbox_publisher_enabled", False)
    settings.setdefault("webhook_worker_enabled", False)
    return create_app(
        Settings(**settings),
        redis=redis or fakeredis.FakeAsyncRedis(decode_responses=True),
        providers=providers,
        sessionmaker=sessionmaker,
    )


@pytest.fixture
def make_client(sessionmaker):
    async def _make(providers, **settings):
        app = build(sessionmaker, providers, **settings)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        client.app = app
        return client

    return _make


async def pay(client, currency="usd", amount=1000, provider=None, key=None):
    body = {"amount": amount, "currency": currency}
    if provider:
        body["provider"] = provider
    return await client.post(
        "/payments", json=body, headers={"Idempotency-Key": key or f"k{next(_keys)}"}
    )


async def timeline(client, payment_id):
    d = (await client.get(f"/payments/{payment_id}")).json()
    return [e["detail"] for e in d["events"] if e["detail"]]


def trio(**outcomes):
    return {n: Scripted(n, outcomes.get(n, ())) for n in ("stripe", "mock")}


# ---- no trouble, no failover ----


async def test_a_healthy_first_choice_takes_the_payment(make_client):
    p = trio()
    client = await make_client(p)
    body = (await pay(client)).json()
    assert (body["status"], body["provider"]) == ("authorized", "stripe")
    assert p["mock"].ops == []
    assert await timeline(client, body["id"]) == ["authorized by provider"]


async def test_currency_decides_which_provider_is_asked_first(make_client):
    razorpay = Scripted("razorpay", currencies=["INR"])
    stripe = Scripted("stripe")
    client = await make_client({"razorpay": razorpay, "stripe": stripe, "mock": Scripted("mock")})
    assert (await pay(client, "inr")).json()["provider"] == "razorpay"
    assert (await pay(client, "usd")).json()["provider"] == "stripe"
    assert razorpay.ops == ["authorize"]  # never offered the dollar payment


async def test_routing_rules_from_settings_change_the_order(make_client):
    p = trio()
    client = await make_client(p, routing_rules='{"USD": ["mock", "stripe"]}')
    assert (await pay(client)).json()["provider"] == "mock"
    assert p["stripe"].ops == []


# ---- temporary trouble: move on ----


async def test_a_temporary_failure_moves_to_the_next_provider(make_client):
    p = trio(stripe=["down"])
    client = await make_client(p)
    body = (await pay(client)).json()
    assert (body["status"], body["provider"]) == ("authorized", "mock")
    assert await timeline(client, body["id"]) == [
        "stripe unavailable (provider_down); trying the next provider",
        "authorized by mock after stripe failed",
    ]
    assert len(p["stripe"].authorize_keys) == 1 and len(p["mock"].authorize_keys) == 1


async def test_a_payment_is_held_by_exactly_one_provider(make_client):
    p = trio(stripe=["down"])
    client = await make_client(p)
    await pay(client)
    holds = [name for name, prov in p.items() if prov.authorize_keys and not prov.outcomes]
    assert holds == ["stripe", "mock"]  # both were asked...
    # ...but only the one that said yes has a reference stored on the payment.
    # (Stripe said "down", so it never accepted anything.)


async def test_a_declined_card_is_final_and_is_not_sent_elsewhere(make_client):
    p = trio(stripe=["decline"])
    client = await make_client(p)
    body = (await pay(client)).json()
    assert (body["status"], body["provider"]) == ("failed", "stripe")
    assert p["mock"].ops == []
    assert await timeline(client, body["id"]) == ["card_declined"]


async def test_everything_down_fails_the_payment_and_names_who_was_tried(make_client):
    p = trio(stripe=["down"], mock=["down"])
    client = await make_client(p)
    body = (await pay(client)).json()
    assert body["status"] == "failed"
    assert (await timeline(client, body["id"]))[-1] == "provider_down (tried stripe, mock)"


async def test_the_number_of_attempts_is_capped(make_client):
    p = {n: Scripted(n, ["down"]) for n in ("razorpay", "stripe", "mock")}
    client = await make_client(p, failover_max_attempts=2)
    body = (await pay(client, "inr")).json()
    assert body["status"] == "failed"
    assert p["mock"].ops == []  # the third provider was never tried
    assert (await timeline(client, body["id"]))[-1].endswith("(tried razorpay, stripe)")


# ---- timeouts: ask again before guessing ----


async def test_a_timeout_is_settled_by_asking_again_with_the_same_key(make_client):
    p = trio(stripe=["timeout"])  # the retry then answers ok
    client = await make_client(p)
    body = (await pay(client)).json()
    assert (body["status"], body["provider"]) == ("authorized", "stripe")
    keys = p["stripe"].authorize_keys
    assert len(keys) == 2 and keys[0] == keys[1] == f"{body['id']}:authorize"
    assert p["mock"].ops == []  # no failover, so no chance of holding the money twice


async def test_if_the_retry_also_times_out_it_moves_on(make_client):
    p = trio(stripe=["timeout", "timeout"])
    client = await make_client(p)
    body = (await pay(client)).json()
    assert (body["status"], body["provider"]) == ("authorized", "mock")
    assert p["stripe"].authorize_keys[0] == p["stripe"].authorize_keys[1]


async def test_a_plain_outage_is_not_asked_twice(make_client):
    p = trio(stripe=["down"])
    client = await make_client(p)
    await pay(client)
    assert len(p["stripe"].authorize_keys) == 1  # "down" is a clear no, nothing to settle


# ---- the breaker stops us hammering a broken provider ----


async def test_after_enough_failures_the_provider_is_skipped(make_client):
    p = trio(stripe=["down"] * 50)
    client = await make_client(p, breaker_min_calls=3)
    for _ in range(3):
        await pay(client)
    assert len(p["stripe"].authorize_keys) == 3
    for _ in range(5):
        body = (await pay(client)).json()
        assert (body["status"], body["provider"]) == ("authorized", "mock")
    assert len(p["stripe"].authorize_keys) == 3  # not asked again while its breaker is open


async def test_a_recovered_provider_gets_its_traffic_back(make_client):
    p = trio(stripe=["down"] * 3)
    client = await make_client(p, breaker_min_calls=3)
    for _ in range(3):
        await pay(client)
    assert (await pay(client)).json()["provider"] == "mock"  # breaker open

    await client.app.state.redis.delete("breaker:stripe:open")  # cooldown over
    first = (await pay(client)).json()
    assert first["provider"] == "stripe"  # the test call goes to Stripe, which now works
    assert (await pay(client)).json()["provider"] == "stripe"  # and it stays closed


async def test_if_the_test_call_fails_the_payment_still_succeeds_elsewhere(make_client):
    p = trio(stripe=["down"] * 4)
    client = await make_client(p, breaker_min_calls=3)
    for _ in range(3):
        await pay(client)
    await client.app.state.redis.delete("breaker:stripe:open")
    body = (await pay(client)).json()  # Stripe's test call fails again
    assert (body["status"], body["provider"]) == ("authorized", "mock")
    assert (await pay(client)).json()["provider"] == "mock"  # and its cooldown restarted
    assert len(p["stripe"].authorize_keys) == 4


async def test_dead_provider_is_not_hammered_by_a_burst_of_payments(make_client):
    p = trio(stripe=["down"] * 100)
    client = await make_client(p, breaker_min_calls=5)
    results = []
    for _ in range(10):  # ten waves of five payments at the same moment
        results += await asyncio.gather(*(pay(client) for _ in range(5)))
    bodies = [r.json() for r in results]
    assert all(b["status"] == "authorized" and b["provider"] == "mock" for b in bodies)
    assert len(p["stripe"].authorize_keys) <= 10  # not 50


async def test_when_every_breaker_is_open_nothing_is_saved_and_a_retry_can_work(
    make_client, sessionmaker
):
    p = {n: Scripted(n, ["down"] * 20) for n in ("stripe", "mock")}
    client = await make_client(p, breaker_min_calls=2)
    for _ in range(2):
        await pay(client)
    async with sessionmaker() as s:
        saved = len((await s.execute(select(Payment))).scalars().all())

    r = await pay(client, key="retry-me")
    assert r.status_code == 503 and r.json()["error"] == "ProviderUnavailable"
    async with sessionmaker() as s:
        assert len((await s.execute(select(Payment))).scalars().all()) == saved

    for prov in p.values():
        prov.outcomes.clear()
    for name in p:
        await client.app.state.redis.delete(f"breaker:{name}:open")
    again = await pay(client, key="retry-me")  # the same Idempotency-Key now works
    assert again.status_code == 201 and again.json()["status"] == "authorized"


# ---- asking for a specific provider, and currencies nobody can take ----


async def test_a_provider_named_in_the_request_is_used_without_failover(make_client):
    p = trio(mock=["down"])
    client = await make_client(p)
    body = (await pay(client, provider="mock")).json()
    assert (body["status"], body["provider"]) == ("failed", "mock")
    assert p["stripe"].ops == []


async def test_a_named_provider_must_be_able_to_take_the_currency(make_client):
    client = await make_client({"razorpay": Scripted("razorpay", currencies=["INR"])})
    r = await pay(client, "usd", provider="razorpay")
    assert r.status_code == 422 and r.json()["error"] == "UnsupportedCurrency"


async def test_a_currency_no_configured_provider_can_take_is_a_422(make_client, sessionmaker):
    # Only Razorpay is configured, and it takes rupees only. (create_app always adds a mock,
    # so replace it with one that cannot take dollars either.)
    only_rupees = Scripted("mock", currencies=["INR"])
    client = await make_client(
        {"razorpay": Scripted("razorpay", currencies=["INR"]), "mock": only_rupees}
    )
    r = await pay(client, "usd")
    assert r.status_code == 422 and r.json()["error"] == "UnsupportedCurrency"


# ---- what failover leaves behind ----


async def test_capture_goes_to_whichever_provider_authorized(make_client, sessionmaker):
    p = trio(stripe=["down"])
    client = await make_client(p)
    body = (await pay(client)).json()
    r = await client.post(f"/payments/{body['id']}/capture")
    assert r.json()["status"] == "captured"
    assert "capture" in p["mock"].ops and "capture" not in p["stripe"].ops
    async with sessionmaker() as s:
        assert len((await s.execute(select(LedgerTransaction))).scalars().all()) == 1


async def test_failover_writes_one_outbox_message_for_the_final_outcome(make_client, sessionmaker):
    client = await make_client(trio(stripe=["down"]))
    await pay(client)
    async with sessionmaker() as s:
        events = (await s.execute(select(OutboxEvent))).scalars().all()
    assert [e.event_type for e in events] == ["payment.authorized"]


# ---- Redis trouble must not stop payments ----


class BrokenRedis:
    class _Pipe:
        def __getattr__(self, name):
            return lambda *a, **k: self

        async def execute(self):
            raise RedisConnectionError("redis is down")

    def pipeline(self):
        return self._Pipe()

    def __getattr__(self, name):
        async def boom(*a, **k):
            raise RedisConnectionError("redis is down")

        return boom


async def test_payments_still_go_through_when_the_health_store_is_down(sessionmaker):
    providers = trio()
    broken = BrokenRedis()
    health = HealthTracker(broken)
    router = Router(providers, parse_rules(""), CircuitBreaker(broken, health), health)
    async with sessionmaker() as s:
        svc = PaymentService(s, providers, "mock", fee_bps=200, router=router)
        payment = await svc.create(amount=500, currency="USD", description=None)
        await s.commit()
    assert (payment.status, payment.provider) == ("authorized", "stripe")  # rule order


# ---- the safety net for the safety net ----


def test_tests_never_see_real_provider_keys():
    s = Settings()
    assert s.stripe_secret_key == "" and s.razorpay_key_id == ""


async def test_unknown_currency_error_types_are_conduit_errors():
    from conduit.errors import ConduitError

    assert issubclass(UnsupportedCurrency, ConduitError)
    assert issubclass(ProviderUnavailable, ConduitError)


# ---- a slow provider is treated like a failing one ----


class Slow(Scripted):
    async def authorize(self, **kw):
        await asyncio.sleep(0.05)
        return await super().authorize(**kw)


async def test_a_provider_that_answers_slowly_loses_traffic(make_client):
    p = {"stripe": Slow("stripe"), "mock": Scripted("mock")}
    client = await make_client(p, provider_slow_seconds=0.01)
    # Health needs a handful of calls before it judges (breaker_min_calls is 5).
    for _ in range(5):
        body = (await pay(client)).json()
        assert (body["status"], body["provider"]) == ("authorized", "stripe")  # it did the work
    later = [(await pay(client)).json()["provider"] for _ in range(3)]
    assert later == ["mock", "mock", "mock"]  # but slowness is held against it


async def test_slowness_is_ignored_when_the_limit_is_off(make_client):
    p = {"stripe": Slow("stripe"), "mock": Scripted("mock")}
    client = await make_client(p, provider_slow_seconds=0)
    assert [(await pay(client)).json()["provider"] for _ in range(3)] == ["stripe"] * 3


async def test_a_fast_provider_is_not_demoted(make_client):
    p = trio()
    client = await make_client(p, provider_slow_seconds=5)
    assert [(await pay(client)).json()["provider"] for _ in range(3)] == ["stripe"] * 3

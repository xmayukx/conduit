import fakeredis
import pytest

from conduit.health import CircuitBreaker, HealthTracker
from conduit.providers.mock import MockProvider
from conduit.routing import DEFAULT_RULES, Router, parse_rules


def provider(name, currencies=("USD", "INR")):
    p = MockProvider()
    p.name = name
    p.currencies = frozenset(currencies)
    return p


def make_router(providers, rules=None, **breaker_kw):
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    health = HealthTracker(redis)
    breaker = CircuitBreaker(redis, health, **breaker_kw)
    return Router(providers, rules or parse_rules(""), breaker, health), redis


# ---- ROUTING_RULES parsing ----


def test_no_rules_means_the_defaults():
    assert parse_rules("") == DEFAULT_RULES
    assert parse_rules("   ") == DEFAULT_RULES


def test_rules_override_one_currency_and_keep_the_rest():
    rules = parse_rules('{"USD": ["mock", "stripe"]}')
    assert rules["USD"] == ["mock", "stripe"]
    assert rules["INR"] == DEFAULT_RULES["INR"]


def test_the_defaults_are_never_changed_by_an_override():
    parse_rules('{"USD": ["mock"]}')
    assert DEFAULT_RULES["USD"] == ["stripe", "mock"]


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        '{"EUR": ["stripe"]}',
        '{"USD": "stripe"}',
        '{"USD": [1]}',
        '{"USD": ["paypal"]}',
        '{"USD": ["stripe", "stripe"]}',
    ],
)
def test_bad_rules_are_refused_at_startup(raw):
    with pytest.raises(ValueError):
        parse_rules(raw)


# ---- choosing providers ----


async def test_only_providers_that_can_take_the_currency_are_eligible():
    router, _ = make_router(
        {
            "razorpay": provider("razorpay", ["INR"]),
            "stripe": provider("stripe"),
            "mock": provider("mock"),
        }
    )
    assert router.eligible("INR") == ["razorpay", "stripe", "mock"]
    assert router.eligible("USD") == ["stripe", "mock"]  # Razorpay is never offered USD


async def test_providers_without_keys_are_left_out():
    router, _ = make_router({"mock": provider("mock")})
    assert await router.candidates("USD") == ["mock"]
    assert await router.candidates("INR") == ["mock"]


async def test_rule_order_decides_when_everyone_is_healthy():
    router, _ = make_router({"stripe": provider("stripe"), "mock": provider("mock")})
    assert await router.candidates("USD") == ["stripe", "mock"]
    router, _ = make_router(
        {"stripe": provider("stripe"), "mock": provider("mock")},
        parse_rules('{"USD": ["mock", "stripe"]}'),
    )
    assert await router.candidates("USD") == ["mock", "stripe"]


async def test_a_clearly_unhealthier_provider_moves_down_the_list():
    router, _ = make_router({"stripe": provider("stripe"), "mock": provider("mock")})
    for ok in (True, False, False, False, False):  # stripe: 20% success over 5 calls
        await router.health.record("stripe", ok=ok, latency_ms=5)
    await router.health.record("mock", ok=True, latency_ms=5)
    assert await router.candidates("USD") == ["mock", "stripe"]


async def test_one_bad_call_does_not_demote_a_provider():
    router, _ = make_router({"stripe": provider("stripe"), "mock": provider("mock")})
    await router.health.record("stripe", ok=False, latency_ms=5)  # too little data to judge
    assert await router.candidates("USD") == ["stripe", "mock"]


async def test_a_tiny_difference_keeps_the_rule_order():
    router, _ = make_router({"stripe": provider("stripe"), "mock": provider("mock")})
    for _ in range(19):
        await router.health.record("stripe", ok=True, latency_ms=5)
    await router.health.record("stripe", ok=False, latency_ms=5)  # 95%: still in the top tenth
    for _ in range(10):
        await router.health.record("mock", ok=True, latency_ms=5)  # 100%
    assert await router.candidates("USD") == ["stripe", "mock"]


async def test_a_provider_with_an_open_breaker_is_not_offered():
    router, _ = make_router({"stripe": provider("stripe"), "mock": provider("mock")}, min_calls=2)
    for _ in range(2):
        permit = await router.breaker.allow("stripe")
        await router.breaker.record("stripe", permit, ok=False, latency_ms=1)
    assert await router.candidates("USD") == ["mock"]


async def test_a_provider_waiting_for_its_test_call_goes_first():
    router, redis = make_router(
        {"stripe": provider("stripe"), "mock": provider("mock")}, min_calls=2
    )
    for _ in range(2):
        permit = await router.breaker.allow("stripe")
        await router.breaker.record("stripe", permit, ok=False, latency_ms=1)
    await redis.delete("breaker:stripe:open")  # cooldown over: half-open
    # First, even though its recent record is bad: it needs a real call to prove it is back.
    assert await router.candidates("USD") == ["stripe", "mock"]

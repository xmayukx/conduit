import asyncio

import fakeredis
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from conduit.health import CircuitBreaker, HealthTracker, Permit, State


class Clock:
    def __init__(self, now=1_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def make(redis=None, clock=None, **kw):
    redis = redis or fakeredis.FakeAsyncRedis(decode_responses=True)
    clock = clock or Clock()
    health = HealthTracker(redis, window_seconds=60, clock=clock)
    breaker = CircuitBreaker(redis, health, **kw)
    return redis, clock, health, breaker


async def call(breaker, name="p", ok=True, latency=10):
    """One call through the breaker, like the payment service does it."""
    permit = await breaker.allow(name)
    if permit.allowed:
        await breaker.record(name, permit, ok=ok, latency_ms=latency)
    return permit


async def end_cooldown(redis, name="p"):
    await redis.delete(f"breaker:{name}:open")


# ---- health window ----


async def test_health_counts_calls_and_scores_them():
    _, _, health, _ = make()
    assert (await health.snapshot("p")).score == 1.0  # no data: assume healthy
    for ok in (True, True, True, False):
        await health.record("p", ok=ok, latency_ms=100)
    h = await health.snapshot("p")
    assert (h.calls, h.failures, h.score, h.avg_latency_ms) == (4, 1, 0.75, 100)


async def test_old_calls_fall_out_of_the_window():
    _, clock, health, _ = make()
    await health.record("p", ok=False, latency_ms=5)
    clock.now += 30
    await health.record("p", ok=True, latency_ms=5)
    assert (await health.snapshot("p")).calls == 2
    clock.now += 45  # the failure is now more than 60s old, the success is not
    h = await health.snapshot("p")
    assert (h.calls, h.failures) == (1, 0)
    clock.now += 60
    assert (await health.snapshot("p")).calls == 0


async def test_providers_are_scored_separately():
    _, _, health, _ = make()
    await health.record("a", ok=False, latency_ms=1)
    assert (await health.snapshot("b")).score == 1.0


async def test_reset_forgets_the_window():
    _, _, health, _ = make()
    await health.record("p", ok=False, latency_ms=1)
    await health.reset("p")
    assert (await health.snapshot("p")).calls == 0


# ---- circuit breaker ----


async def test_breaker_stays_closed_below_the_minimum_number_of_calls():
    _, _, _, breaker = make(min_calls=5)
    for _ in range(4):  # all failures, but too few to judge
        await call(breaker, ok=False)
    assert await breaker.state("p") == State.CLOSED


async def test_breaker_opens_when_half_the_recent_calls_fail():
    _, _, _, breaker = make(min_calls=5, failure_ratio=0.5)
    for ok in (True, True, False, False, False):  # 3 of 5 failed
        await call(breaker, ok=ok)
    assert await breaker.state("p") == State.OPEN
    assert not (await breaker.allow("p")).allowed
    assert 0 < await breaker.retry_after("p") <= 30


async def test_breaker_stays_closed_when_failures_are_a_small_share():
    _, _, _, breaker = make(min_calls=5, failure_ratio=0.5)
    for ok in (True,) * 8 + (False, False):  # 20% failed
        await call(breaker, ok=ok)
    assert await breaker.state("p") == State.CLOSED


async def test_an_open_breaker_for_one_provider_does_not_affect_another():
    _, _, _, breaker = make(min_calls=2)
    for _ in range(2):
        await call(breaker, "a", ok=False)
    assert await breaker.state("a") == State.OPEN
    assert await breaker.state("b") == State.CLOSED


async def test_after_the_cooldown_exactly_one_test_call_gets_through():
    redis, _, _, breaker = make(min_calls=2)
    for _ in range(2):
        await call(breaker, ok=False)
    await end_cooldown(redis)
    assert await breaker.state("p") == State.HALF_OPEN

    permits = await asyncio.gather(*(breaker.allow("p") for _ in range(25)))
    assert sum(p.allowed for p in permits) == 1
    assert sum(p.probe for p in permits) == 1


async def test_a_good_test_call_closes_the_breaker_and_clears_old_failures():
    redis, _, health, breaker = make(min_calls=2)
    for _ in range(2):
        await call(breaker, ok=False)
    await end_cooldown(redis)
    probe = await call(breaker, ok=True)
    assert probe.probe
    assert await breaker.state("p") == State.CLOSED
    assert (await health.snapshot("p")).failures == 0  # the old failures are forgotten
    # and one new failure does not trip it straight away
    await call(breaker, ok=False)
    assert await breaker.state("p") == State.CLOSED


async def test_a_bad_test_call_opens_it_again_for_a_full_cooldown():
    redis, _, _, breaker = make(min_calls=2, cooldown_seconds=30)
    for _ in range(2):
        await call(breaker, ok=False)
    await end_cooldown(redis)
    probe = await call(breaker, ok=False)
    assert probe.probe
    assert await breaker.state("p") == State.OPEN
    assert 25 < await breaker.retry_after("p") <= 30
    # the probe lease was given back, so the next cooldown ends with a fresh probe
    await end_cooldown(redis)
    assert (await breaker.allow("p")).probe


async def test_calls_that_finish_while_open_do_not_extend_the_cooldown():
    redis, _, _, breaker = make(min_calls=2, cooldown_seconds=30)
    for _ in range(2):
        await call(breaker, ok=False)
    await redis.expire("breaker:p:open", 10)
    # slow calls that started before the trip now report failures
    for _ in range(3):
        await breaker.record("p", Permit(True), ok=False, latency_ms=1)
    assert await breaker.retry_after("p") <= 10


async def test_a_crashed_probe_does_not_block_the_breaker_forever():
    redis, _, _, breaker = make(min_calls=2, probe_lease_seconds=15)
    for _ in range(2):
        await call(breaker, ok=False)
    await end_cooldown(redis)
    assert (await breaker.allow("p")).probe  # takes the lease and never reports back
    assert not (await breaker.allow("p")).allowed
    await redis.delete("breaker:p:probe")  # the lease expires
    assert (await breaker.allow("p")).probe


# ---- random sequences: the state rules hold whatever happens ----

OPS = st.lists(st.sampled_from(["ok", "fail", "cooldown_over", "burst"]), min_size=1, max_size=80)


async def _run(ops):
    redis, _, _, breaker = make(min_calls=3, failure_ratio=0.5)
    for op in ops:
        before = await breaker.state("p")
        if op == "cooldown_over":
            await end_cooldown(redis)
        elif op == "burst":
            permits = await asyncio.gather(*(breaker.allow("p") for _ in range(6)))
            probes = sum(p.probe for p in permits)
            assert probes <= 1, "more than one test call at once"
            if before == State.OPEN:
                assert not any(p.allowed for p in permits), "open breaker let a call through"
            if before == State.CLOSED:
                assert all(p.allowed and not p.probe for p in permits)
            await redis.delete("breaker:p:probe")  # these test calls never report back
        else:
            ok = op == "ok"
            permit = await breaker.allow("p")
            if before == State.OPEN:
                assert not permit.allowed
            if permit.allowed:
                await breaker.record("p", permit, ok=ok, latency_ms=1)
                if permit.probe:
                    expected = State.CLOSED if ok else State.OPEN
                    assert await breaker.state("p") == expected, "a test call must settle it"

        after = await breaker.state("p")
        assert after in set(State)
        tripped = await redis.exists("breaker:p:tripped")
        assert (after == State.CLOSED) == (not tripped)


@settings(max_examples=150, deadline=None)
@given(OPS)
def test_breaker_state_rules_hold_for_any_sequence(ops):
    asyncio.run(_run(ops))


@pytest.mark.parametrize("ratio", [0.0, 0.5, 1.0])
async def test_ratio_edges(ratio):
    _, _, _, breaker = make(min_calls=2, failure_ratio=ratio)
    await call(breaker, ok=True)
    await call(breaker, ok=False)
    expected = State.CLOSED if ratio == 1.0 else State.OPEN
    # 1 of 2 failed: opens at ratio 0.0 and 0.5, stays closed at 1.0
    assert await breaker.state("p") == expected

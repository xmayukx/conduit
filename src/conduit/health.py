"""Provider health and a circuit breaker. All state lives in Redis, so every API process agrees.

Health is a rolling record of recent calls, kept in 10-second buckets. A call counts as a
failure only when the provider itself is in trouble (timeout, 5xx, 429, "down"). A card that
the bank refuses is a normal answer, so it counts as healthy.

The breaker has three states:

    closed     calls go through
    open       too many recent failures: no calls for `cooldown_seconds`
    half-open  the cooldown is over: ONE test call (the probe) is let through.
               Success closes the breaker; failure opens it again.

The keys are:  breaker:<p>:tripped  (stays until the breaker closes)
               breaker:<p>:open     (expires after the cooldown)
               breaker:<p>:probe    (a short lease held by the one test call)
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from redis.asyncio import Redis

from conduit.telemetry import BREAKER_TRIPS

BUCKET_SECONDS = 10


@dataclass(frozen=True)
class Health:
    calls: int  # successes plus failures inside the window
    failures: int
    score: float  # share of calls that went well; 1.0 when there is no data
    avg_latency_ms: int | None

    @property
    def tenths(self) -> int:
        """Success rate in tenths, rounded half up with whole numbers: 0 to 10, 10 if no data."""
        if not self.calls:
            return 10
        return ((self.calls - self.failures) * 10 + self.calls // 2) // self.calls


class HealthTracker:
    def __init__(
        self,
        redis: Redis,
        window_seconds: int = 60,
        clock: Callable[[], float] = time.time,
    ):
        self.redis = redis
        self.window_seconds = window_seconds
        self.clock = clock

    def _buckets(self) -> range:
        now = int(self.clock() // BUCKET_SECONDS)
        return range(now - self.window_seconds // BUCKET_SECONDS, now + 1)

    @staticmethod
    def _key(provider: str, bucket: int) -> str:
        return f"health:{provider}:{bucket}"

    async def record(self, provider: str, *, ok: bool, latency_ms: int) -> None:
        key = self._key(provider, int(self.clock() // BUCKET_SECONDS))
        pipe = self.redis.pipeline()
        pipe.hincrby(key, "ok" if ok else "fail", 1)
        pipe.hincrby(key, "latency_ms", max(latency_ms, 0))
        pipe.hincrby(key, "timed", 1)
        pipe.expire(key, self.window_seconds * 2)
        await pipe.execute()

    async def snapshot(self, provider: str) -> Health:
        pipe = self.redis.pipeline()
        for bucket in self._buckets():
            pipe.hgetall(self._key(provider, bucket))
        ok = fail = latency = timed = 0
        for row in await pipe.execute():
            ok += int(row.get("ok", 0))
            fail += int(row.get("fail", 0))
            latency += int(row.get("latency_ms", 0))
            timed += int(row.get("timed", 0))
        calls = ok + fail
        return Health(
            calls=calls,
            failures=fail,
            score=ok / calls if calls else 1.0,
            avg_latency_ms=round(latency / timed) if timed else None,
        )

    async def reset(self, provider: str) -> None:
        """Forget the recent past, so old failures cannot trip a breaker that just closed."""
        await self.redis.delete(*(self._key(provider, b) for b in self._buckets()))


class State(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True)
class Permit:
    allowed: bool
    probe: bool = False  # True when this is the single test call of a half-open breaker


class CircuitBreaker:
    def __init__(
        self,
        redis: Redis,
        health: HealthTracker,
        *,
        min_calls: int = 5,
        failure_ratio: float = 0.5,
        cooldown_seconds: int = 30,
        probe_lease_seconds: int = 15,
    ):
        self.redis = redis
        self.health = health
        self.min_calls = min_calls
        self.failure_ratio = failure_ratio
        self.cooldown_seconds = cooldown_seconds
        self.probe_lease_seconds = probe_lease_seconds

    @staticmethod
    def _k(provider: str, part: str) -> str:
        return f"breaker:{provider}:{part}"

    async def state(self, provider: str) -> State:
        if not await self.redis.exists(self._k(provider, "tripped")):
            return State.CLOSED
        if await self.redis.exists(self._k(provider, "open")):
            return State.OPEN
        return State.HALF_OPEN

    async def retry_after(self, provider: str) -> int:
        """Seconds until an open breaker allows a test call (0 if it is not open)."""
        return max(await self.redis.ttl(self._k(provider, "open")), 0)

    async def allow(self, provider: str) -> Permit:
        state = await self.state(provider)
        if state == State.CLOSED:
            return Permit(True)
        if state == State.OPEN:
            return Permit(False)
        # Half-open: whoever sets the lease first gets to make the one test call.
        got = await self.redis.set(
            self._k(provider, "probe"), "1", nx=True, ex=self.probe_lease_seconds
        )
        return Permit(bool(got), probe=bool(got))

    async def record(self, provider: str, permit: Permit, *, ok: bool, latency_ms: int) -> None:
        """Report how a permitted call went."""
        await self.health.record(provider, ok=ok, latency_ms=latency_ms)
        if permit.probe:
            await self.redis.delete(self._k(provider, "probe"))
            if ok:
                await self.redis.delete(self._k(provider, "tripped"))
                await self.health.reset(provider)
            else:
                await self._open(provider, force=True)
        elif not ok:
            await self._maybe_trip(provider)

    async def _maybe_trip(self, provider: str) -> None:
        if await self.state(provider) != State.CLOSED:
            return  # already tripped; calls still finishing do not change that
        h = await self.health.snapshot(provider)
        if h.calls >= self.min_calls and h.failures / h.calls >= self.failure_ratio:
            await self._open(provider, force=False)

    async def _open(self, provider: str, *, force: bool) -> None:
        BREAKER_TRIPS.labels(provider).inc()
        await self.redis.set(self._k(provider, "tripped"), "1")
        # NX: two calls tripping at once must not stretch the cooldown. A failed probe
        # always restarts it.
        await self.redis.set(self._k(provider, "open"), "1", ex=self.cooldown_seconds, nx=not force)

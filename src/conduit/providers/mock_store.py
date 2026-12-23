"""Where the mock provider keeps its own books.

A real provider remembers what it did whether or not our request later succeeds. The mock
needs the same memory, outside our database transaction, so reconciliation has something
independent to compare against and tests can plant mistakes in it.
"""

import json
from dataclasses import asdict
from datetime import datetime

from redis.asyncio import Redis
from redis.exceptions import RedisError

from conduit.providers.base import ProviderRecord

KEY = "mock:records"


class MemoryMockStore:
    def __init__(self) -> None:
        self._records: dict[str, ProviderRecord] = {}

    async def get(self, reference: str) -> ProviderRecord | None:
        return self._records.get(reference)

    async def put(self, record: ProviderRecord) -> None:
        self._records[record.reference] = record

    async def delete(self, reference: str) -> None:
        self._records.pop(reference, None)

    async def all(self) -> list[ProviderRecord]:
        return list(self._records.values())


class RedisMockStore:
    """Shared between processes, so the API and a separate reconcile job see the same books.

    Best effort: if Redis is down the mock keeps working and simply stops recording.
    """

    def __init__(self, redis: Redis, key: str = KEY):
        self._redis = redis
        self._key = key

    async def get(self, reference: str) -> ProviderRecord | None:
        try:
            raw = await self._redis.hget(self._key, reference)
        except RedisError:
            return None
        return _decode(raw) if raw else None

    async def put(self, record: ProviderRecord) -> None:
        try:
            await self._redis.hset(self._key, record.reference, _encode(record))
        except RedisError:
            pass

    async def delete(self, reference: str) -> None:
        try:
            await self._redis.hdel(self._key, reference)
        except RedisError:
            pass

    async def all(self) -> list[ProviderRecord]:
        try:
            raw = await self._redis.hvals(self._key)
        except RedisError:
            return []
        return [_decode(r) for r in raw]


def _encode(record: ProviderRecord) -> str:
    data = asdict(record)
    data["created_at"] = record.created_at.isoformat() if record.created_at else None
    return json.dumps(data)


def _decode(raw: str) -> ProviderRecord:
    data = json.loads(raw)
    data["aliases"] = tuple(data.get("aliases") or ())
    if data.get("created_at"):
        data["created_at"] = datetime.fromisoformat(data["created_at"])
    return ProviderRecord(**data)

"""Idempotency-Key handling.

Two layers, on purpose:
  1. A Redis lock (SET NX EX) keeps concurrent duplicates from doing the work twice.
  2. A unique row in Postgres, written in the SAME transaction as the payment, is the
     real guarantee. If the lock ever expires mid-request and two workers race, only
     one commit wins; the loser rolls back and replays the winner's response.

Only successful (2xx) results are saved. A request that raised a business error
(409, 422...) wrote nothing, so the client can safely retry with the same key.
"""

import asyncio
import hashlib
import json
import secrets
from collections.abc import Awaitable, Callable

from fastapi import Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from conduit.errors import IdempotencyInProgress, IdempotencyMismatch
from conduit.models import IdempotencyKey

Work = Callable[[AsyncSession], Awaitable[tuple[int, dict]]]


def fingerprint(method: str, path: str, body: bytes) -> str:
    try:
        canonical = (
            json.dumps(json.loads(body), sort_keys=True, separators=(",", ":")) if body else ""
        )
    except ValueError:
        canonical = body.decode("utf-8", "replace")
    return hashlib.sha256(f"{method} {path} {canonical}".encode()).hexdigest()


class IdempotencyService:
    def __init__(
        self,
        redis: Redis,
        sessionmaker: async_sessionmaker,
        lock_ttl: int = 30,
        wait_seconds: float = 10.0,
    ):
        self.redis = redis
        self.sessionmaker = sessionmaker
        self.lock_ttl = lock_ttl
        self.wait_seconds = wait_seconds

    async def execute(self, request: Request, key: str | None, work: Work) -> JSONResponse:
        """Run `work` once per key. Without a key, just run it in its own transaction."""
        if key is None:
            async with self.sessionmaker() as session:
                status, body = await work(session)
                await session.commit()
            return JSONResponse(body, status_code=status)

        fp = fingerprint(request.method, request.url.path, await request.body())
        if caller := getattr(request.state, "caller", None):
            # Callers pick their own keys, so keep them apart. Hashed to fit the column.
            key = f"{caller}:{hashlib.sha256(key.encode()).hexdigest()}"
        status, body, replayed = await self._run(key, fp, work)
        headers = {"Idempotent-Replayed": "true"} if replayed else None
        return JSONResponse(body, status_code=status, headers=headers)

    async def _lookup(self, key: str, fp: str) -> tuple[int, dict] | None:
        async with self.sessionmaker() as session:
            row = await session.get(IdempotencyKey, key)
        if row is None:
            return None
        if row.request_hash != fp:
            raise IdempotencyMismatch("Idempotency-Key was already used with a different request")
        return row.response_status, row.response_body

    async def _run(self, key: str, fp: str, work: Work) -> tuple[int, dict, bool]:
        if (saved := await self._lookup(key, fp)) is not None:
            return (*saved, True)

        lock_key, token = f"idem:{key}", secrets.token_hex(8)
        if not await self.redis.set(lock_key, token, nx=True, ex=self.lock_ttl):
            return (*await self._wait_for_winner(key, fp), True)

        try:
            if (saved := await self._lookup(key, fp)) is not None:  # finished while we queued
                return (*saved, True)
            async with self.sessionmaker() as session:
                session.info["idempotency"] = (key, fp)  # so a create can be resumed
                status, body = await work(session)
                session.add(
                    IdempotencyKey(
                        key=key, request_hash=fp, response_status=status, response_body=body
                    )
                )
                try:
                    await session.commit()
                except IntegrityError:
                    await session.rollback()
                    saved = await self._lookup(key, fp)
                    if saved is None:
                        raise
                    return (*saved, True)
            return status, body, False
        finally:
            if await self.redis.get(lock_key) == token:
                await self.redis.delete(lock_key)

    async def _wait_for_winner(self, key: str, fp: str) -> tuple[int, dict]:
        deadline = asyncio.get_running_loop().time() + self.wait_seconds
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
            if (saved := await self._lookup(key, fp)) is not None:
                return saved
            if not await self.redis.exists(f"idem:{key}"):
                # Lock is gone. The winner may have committed between our lookup and
                # this check, so look once more before deciding it failed.
                if (saved := await self._lookup(key, fp)) is not None:
                    return saved
                break  # winner finished without saving (it failed): caller may retry
        raise IdempotencyInProgress("A request with this Idempotency-Key is still in progress")

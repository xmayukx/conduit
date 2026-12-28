import os

import fakeredis
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from conduit import models  # noqa: F401
from conduit.config import Settings
from conduit.db import Base, make_sessionmaker
from conduit.main import create_app
from conduit.providers.mock import MockProvider

# Tests must never read the developer's .env: it holds real sandbox keys, and with routing a
# test could end up calling the real Stripe. Settings() in a test sees defaults only.
Settings.model_config["env_file"] = None
for _name in (
    "API_KEYS",
    "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
    "RAZORPAY_KEY_ID",
    "RAZORPAY_KEY_SECRET",
    "RAZORPAY_WEBHOOK_SECRET",
):
    os.environ.pop(_name, None)


@pytest.fixture
async def sessionmaker(tmp_path):
    # SQLite by default so tests need no services; CI sets TEST_DATABASE_URL to Postgres.
    url = os.environ.get("TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{tmp_path / 'test.db'}"
    engine = create_async_engine(url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield make_sessionmaker(engine)
    await engine.dispose()


@pytest.fixture
def provider():
    return MockProvider()


@pytest.fixture
async def client(sessionmaker, provider):
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    app = create_app(
        Settings(idempotency_wait_seconds=5),
        redis=redis,
        provider=provider,
        sessionmaker=sessionmaker,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


@pytest.fixture
def count_rows(sessionmaker):
    async def _count(model) -> int:
        async with sessionmaker() as s:
            return len((await s.execute(select(model))).scalars().all())

    return _count

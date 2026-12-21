from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text

from conduit import errors
from conduit.api import payments
from conduit.config import Settings, get_settings
from conduit.db import make_engine, make_sessionmaker
from conduit.idempotency import IdempotencyService
from conduit.providers.base import PaymentProvider
from conduit.providers.mock import MockProvider

STATUS_FOR_ERROR: dict[type[Exception], int] = {
    errors.PaymentNotFound: 404,
    errors.InvalidTransition: 409,
    errors.InvalidAmount: 422,
    errors.IdempotencyMismatch: 422,
    errors.IdempotencyInProgress: 409,
    errors.ProviderError: 502,
}


def create_app(
    settings: Settings | None = None,
    *,
    redis: Redis | None = None,
    provider: PaymentProvider | None = None,
    sessionmaker=None,
) -> FastAPI:
    settings = settings or get_settings()

    engine = None
    if sessionmaker is None:
        engine = make_engine(settings.database_url)
        sessionmaker = make_sessionmaker(engine)
    redis = redis or Redis.from_url(settings.redis_url, decode_responses=True)
    provider = provider or MockProvider(settings.mock_latency_ms, settings.mock_failure_rate)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        await redis.aclose()
        if engine is not None:
            await engine.dispose()

    app = FastAPI(title="Conduit", version="0.1.0", lifespan=lifespan)
    app.state.sessionmaker = sessionmaker
    app.state.redis = redis
    app.state.provider = provider
    app.state.idempotency = IdempotencyService(
        redis, sessionmaker, settings.idempotency_lock_ttl, settings.idempotency_wait_seconds
    )

    @app.exception_handler(errors.ConduitError)
    async def conduit_error(_: Request, exc: errors.ConduitError):
        code = STATUS_FOR_ERROR.get(type(exc), 400)
        return JSONResponse({"error": type(exc).__name__, "detail": str(exc)}, status_code=code)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        try:
            async with sessionmaker() as session:
                await session.execute(text("SELECT 1"))
            await redis.ping()
        except Exception as exc:  # report, don't crash
            return JSONResponse({"status": "unavailable", "detail": str(exc)}, status_code=503)
        return {"status": "ready"}

    app.include_router(payments.router)
    return app


app = create_app()

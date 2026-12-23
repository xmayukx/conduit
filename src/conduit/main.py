import asyncio
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from sqlalchemy import text

from conduit import errors
from conduit.api import payments, webhooks
from conduit.api import providers as provider_api
from conduit.config import Settings, get_settings
from conduit.db import make_engine, make_sessionmaker
from conduit.health import CircuitBreaker, HealthTracker
from conduit.idempotency import IdempotencyService
from conduit.outbox import OutboxPublisher
from conduit.providers.base import PaymentProvider
from conduit.providers.mock import MockProvider
from conduit.providers.mock_store import RedisMockStore
from conduit.providers.razorpay import RazorpayProvider
from conduit.providers.stripe import StripeProvider
from conduit.routing import Router, parse_rules
from conduit.webhooks.worker import WebhookWorker

STATUS_FOR_ERROR: dict[type[Exception], int] = {
    errors.PaymentNotFound: 404,
    errors.InvalidTransition: 409,
    errors.InvalidAmount: 422,
    errors.IdempotencyMismatch: 422,
    errors.IdempotencyInProgress: 409,
    errors.ProviderError: 502,
    errors.UnknownProvider: 422,
    errors.UnsupportedCurrency: 422,
    errors.ProviderUnavailable: 503,
}


def create_app(
    settings: Settings | None = None,
    *,
    redis: Redis | None = None,
    provider: PaymentProvider | None = None,
    providers: dict[str, PaymentProvider] | None = None,
    sessionmaker=None,
) -> FastAPI:
    settings = settings or get_settings()

    engine = None
    if sessionmaker is None:
        engine = make_engine(settings.database_url)
        sessionmaker = make_sessionmaker(engine)
    redis = redis or Redis.from_url(settings.redis_url, decode_responses=True)
    provider = provider or MockProvider(
        settings.mock_latency_ms, settings.mock_failure_rate, store=RedisMockStore(redis)
    )
    registry: dict[str, PaymentProvider] = {provider.name: provider}
    if settings.stripe_secret_key:
        registry["stripe"] = StripeProvider(settings.stripe_secret_key)
    if settings.razorpay_key_id:
        registry["razorpay"] = RazorpayProvider(
            settings.razorpay_key_id, settings.razorpay_key_secret
        )
    registry.update(providers or {})
    default_provider = (
        settings.default_provider if settings.default_provider in registry else "mock"
    )
    health = HealthTracker(redis, settings.breaker_window_seconds)
    breaker = CircuitBreaker(
        redis,
        health,
        min_calls=settings.breaker_min_calls,
        failure_ratio=settings.breaker_failure_ratio,
        cooldown_seconds=settings.breaker_cooldown_seconds,
    )
    router = Router(registry, parse_rules(settings.routing_rules), breaker, health)
    wakeup = asyncio.Event()
    worker = WebhookWorker(sessionmaker, settings, wakeup)
    publisher = OutboxPublisher(sessionmaker, redis, settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        task = (
            asyncio.create_task(worker.run_forever()) if settings.webhook_worker_enabled else None
        )
        outbox_task = (
            asyncio.create_task(publisher.run_forever())
            if settings.outbox_publisher_enabled
            else None
        )
        yield
        for t in (task, outbox_task):
            if t:
                t.cancel()
        for impl in registry.values():
            if hasattr(impl, "aclose"):
                await impl.aclose()
        await redis.aclose()
        if engine is not None:
            await engine.dispose()

    app = FastAPI(title="Conduit", version="0.1.0", lifespan=lifespan)
    app.state.sessionmaker = sessionmaker
    app.state.redis = redis
    app.state.providers = registry
    app.state.router = router
    app.state.default_provider = default_provider
    app.state.settings = settings
    app.state.webhook_wakeup = wakeup
    app.state.webhook_worker = worker
    app.state.outbox_publisher = publisher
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
    app.include_router(webhooks.router)
    app.include_router(provider_api.router)
    return app


app = create_app()

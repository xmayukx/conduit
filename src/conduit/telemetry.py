"""What Conduit reports about itself: metrics for Prometheus and traces for OpenTelemetry.

Metrics are plain Prometheus counters, histograms and gauges, served at GET /metrics.
Labels are kept to a few fixed words (provider, outcome, route template, status class), never
a payment id or an amount, so the number of time series stays small.

Traces are switched on only when OTEL_EXPORTER_OTLP_ENDPOINT is set. Without it nothing is
exported and the tracing calls cost almost nothing.
"""

import logging
import time

from fastapi import FastAPI
from opentelemetry import trace
from prometheus_client import Counter, Gauge, Histogram
from sqlalchemy import func, select

log = logging.getLogger("conduit.telemetry")
tracer = trace.get_tracer("conduit")

# Latency buckets in seconds: fine at the low end, because most calls are fast.
BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

HTTP_REQUESTS = Counter(
    "conduit_http_requests_total", "HTTP requests", ["method", "route", "status"]
)
HTTP_SECONDS = Histogram(
    "conduit_http_request_duration_seconds",
    "HTTP request time",
    ["method", "route"],
    buckets=BUCKETS,
)
PROVIDER_CALLS = Counter(
    "conduit_provider_calls_total",
    "Provider authorize calls. outcome: ok | declined (a normal no) | unavailable (trouble)",
    ["provider", "outcome"],
)
PROVIDER_SECONDS = Histogram(
    "conduit_provider_call_duration_seconds",
    "Provider authorize time",
    ["provider"],
    buckets=BUCKETS,
)
STATUS_CHANGES = Counter(
    "conduit_payment_status_changes_total", "Payments moving to a status", ["status"]
)
FAILOVERS = Counter(
    "conduit_failovers_total",
    "Payments that succeeded only because another provider took over",
    ["from_provider", "to_provider"],
)
BREAKER_TRIPS = Counter("conduit_breaker_trips_total", "Circuit breaker openings", ["provider"])
WEBHOOKS = Counter(
    "conduit_webhook_events_total",
    "Webhook events handled. outcome: processed | ignored | retry | dead",
    ["provider", "outcome"],
)

BREAKER_STATE = Gauge(
    "conduit_breaker_state", "Circuit breaker: 0 closed, 1 half-open, 2 open", ["provider"]
)
OUTBOX_PENDING = Gauge("conduit_outbox_pending", "Outbox messages not yet sent to Redis")
DEAD_LETTERS = Gauge("conduit_dead_letter_events", "Webhook events that gave up")
RECON_OPEN = Gauge("conduit_reconciliation_open_findings", "Reconciliation findings to review")

BREAKER_VALUE = {"closed": 0, "half_open": 1, "open": 2}
QUIET_PATHS = {"/healthz", "/readyz", "/metrics"}


class MetricsMiddleware:
    """Counts and times every HTTP request. Plain ASGI, so it adds no extra task per request."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] in QUIET_PATHS:
            return await self.app(scope, receive, send)
        started = time.perf_counter()
        status = 500  # if the app raises before answering, that is what the caller sees

        async def send_wrapper(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_wrapper)
        finally:
            # The route template ("/payments/{payment_id}"), never the real path.
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            method = scope["method"]
            HTTP_REQUESTS.labels(method, route, f"{status // 100}xx").inc()
            HTTP_SECONDS.labels(method, route).observe(time.perf_counter() - started)


def observe_provider_call(provider: str, *, ok: bool, soft: bool, seconds: float) -> None:
    outcome = "ok" if ok else ("unavailable" if soft else "declined")
    PROVIDER_CALLS.labels(provider, outcome).inc()
    PROVIDER_SECONDS.labels(provider).observe(seconds)


async def refresh_gauges(app: FastAPI) -> None:
    """Read the values that are state, not events. Called on each scrape; each read is cheap.

    A failing read leaves the old value and logs, so one broken dependency never makes
    /metrics itself fail.
    """
    from conduit.models import DeadLetterEvent, OutboxEvent, ReconciliationFinding

    router = app.state.router
    for name in app.state.providers:
        try:
            state = await router.breaker.state(name)
            BREAKER_STATE.labels(name).set(BREAKER_VALUE[state.value])
        except Exception:
            log.warning("could not read breaker state for %s", name, exc_info=True)
    try:
        async with app.state.sessionmaker() as session:

            async def count(column, *where) -> int:
                return (
                    await session.execute(select(func.count(column)).where(*where))
                ).scalar_one()

            OUTBOX_PENDING.set(await count(OutboxEvent.id, OutboxEvent.published_at.is_(None)))
            DEAD_LETTERS.set(await count(DeadLetterEvent.id))
            RECON_OPEN.set(
                await count(ReconciliationFinding.id, ReconciliationFinding.status == "open")
            )
    except Exception:
        log.warning("could not read database gauges", exc_info=True)


def setup_tracing(app: FastAPI, engine, endpoint: str, service_name: str = "conduit-api"):
    """Send traces to an OTLP collector (Jaeger here). Returns the provider, or None if off."""
    if not endpoint:
        return None
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.redis import RedisInstrumentor
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint.rstrip("/") + "/v1/traces"))
    )
    trace.set_tracer_provider(provider)
    FastAPIInstrumentor.instrument_app(
        app, tracer_provider=provider, excluded_urls="healthz,readyz,metrics"
    )
    HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    RedisInstrumentor().instrument(tracer_provider=provider)
    if engine is not None:
        SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine, tracer_provider=provider)
    return provider

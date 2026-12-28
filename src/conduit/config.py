from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://conduit:conduit@localhost:5432/conduit"
    redis_url: str = "redis://localhost:6379/0"

    default_provider: str = "mock"

    # "name:scope:key" entries, comma separated (see auth.py). Empty = no authentication.
    api_keys: str = ""

    # Sandbox keys only. The adapters refuse anything that is not a test key.
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    # Only for the benchmark rig, which points this at a fake Stripe behind Toxiproxy.
    stripe_base_url: str = "https://api.stripe.com"
    razorpay_key_id: str = ""
    razorpay_key_secret: str = ""
    razorpay_webhook_secret: str = ""

    webhook_worker_enabled: bool = True
    webhook_poll_seconds: float = 5.0
    webhook_max_attempts: int = 6
    webhook_backoff_base_seconds: float = 2.0
    webhook_backoff_cap_seconds: float = 300.0

    # Illustrative provider fee in basis points (200 = 2%). Not read from Stripe or Razorpay.
    fee_basis_points: int = Field(default=200, ge=0, le=10_000)

    outbox_publisher_enabled: bool = True
    outbox_poll_seconds: float = 1.0
    outbox_batch_size: int = 100
    outbox_stream: str = "conduit.events"

    # Routing and failover. ROUTING_RULES is JSON, e.g. {"USD": ["mock", "stripe"]}; unset
    # currencies use the defaults in routing.py.
    routing_rules: str = ""
    failover_max_attempts: int = Field(default=3, ge=1, le=10)
    breaker_window_seconds: int = Field(default=60, ge=10)
    breaker_min_calls: int = Field(default=5, ge=1)
    breaker_failure_ratio: float = Field(default=0.5, gt=0, le=1)
    breaker_cooldown_seconds: int = Field(default=30, ge=1)

    # A provider that is slow ties up a database connection per call (the pool is small), so a
    # slow or silent provider can stall the whole API. These two limits keep that short.
    # The deadline is per network step (connect, send, read), not for the whole call.
    provider_timeout_seconds: float = Field(default=3.0, gt=0)
    # A call that works but takes longer than this counts against the provider's health, so the
    # router moves to the next provider. 0 turns this off.
    provider_slow_seconds: float = Field(default=1.0, ge=0)
    # How long a payment stays reserved for a running provider call. After this the call is
    # taken to have died with its process, and a retry may carry on. Keep it well above the
    # longest real call (a few attempts, each within the timeout above).
    provider_operation_timeout_seconds: float = Field(default=60.0, ge=0)

    # Demo switch for the mock provider. Off unless both are set. Never on a public server.
    admin_enabled: bool = False
    admin_token: str = ""

    # A payment that waits for the customer (Razorpay) and is still unpaid after this long is
    # closed as canceled, once the provider confirms nothing was paid.
    # Where to send traces (an OTLP/HTTP collector, e.g. http://jaeger:4318). Empty = no traces.
    otel_exporter_otlp_endpoint: str = ""

    expiry_enabled: bool = True
    payment_expiry_minutes: int = Field(default=30, ge=1)
    expiry_poll_seconds: float = Field(default=60.0, gt=0)
    expiry_batch_size: int = Field(default=100, ge=1)

    # Reconciliation. A payment younger than the settle time is left for the next run, so a
    # request still in flight is not mistaken for a mismatch.
    recon_settle_seconds: int = Field(default=120, ge=0)
    recon_lookback_hours: int = Field(default=24, ge=1)
    recon_overlap_seconds: int = Field(default=600, ge=0)
    recon_hour_utc: int = Field(default=2, ge=0, le=23)
    recon_lock_seconds: int = Field(default=900, ge=10)

    mock_latency_ms: int = 0
    mock_failure_rate: float = 0.0

    idempotency_lock_ttl: int = 30
    idempotency_wait_seconds: float = 10.0


@lru_cache
def get_settings() -> Settings:
    return Settings()

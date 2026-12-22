from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://conduit:conduit@localhost:5432/conduit"
    redis_url: str = "redis://localhost:6379/0"

    default_provider: str = "mock"

    # Sandbox keys only. The adapters refuse anything that is not a test key.
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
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

    mock_latency_ms: int = 0
    mock_failure_rate: float = 0.0

    idempotency_lock_ttl: int = 30
    idempotency_wait_seconds: float = 10.0


@lru_cache
def get_settings() -> Settings:
    return Settings()

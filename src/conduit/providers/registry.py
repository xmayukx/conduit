"""Build the set of providers from settings. Used by the API and by the reconcile job."""

from redis.asyncio import Redis

from conduit.config import Settings
from conduit.providers.base import PaymentProvider
from conduit.providers.mock import MockProvider
from conduit.providers.mock_store import RedisMockStore
from conduit.providers.razorpay import RazorpayProvider
from conduit.providers.stripe import StripeProvider


def build_registry(
    settings: Settings, redis: Redis, mock: PaymentProvider | None = None
) -> dict[str, PaymentProvider]:
    mock = mock or MockProvider(
        settings.mock_latency_ms, settings.mock_failure_rate, store=RedisMockStore(redis)
    )
    registry: dict[str, PaymentProvider] = {mock.name: mock}
    if settings.stripe_secret_key:
        registry["stripe"] = StripeProvider(
            settings.stripe_secret_key,
            base_url=settings.stripe_base_url,
            timeout=settings.provider_timeout_seconds,
        )
    if settings.razorpay_key_id:
        registry["razorpay"] = RazorpayProvider(
            settings.razorpay_key_id,
            settings.razorpay_key_secret,
            timeout=settings.provider_timeout_seconds,
        )
    return registry

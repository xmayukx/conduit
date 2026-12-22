import hmac
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Request
from redis.exceptions import RedisError

from conduit.providers.mock import MockProvider
from conduit.schemas import ProviderControl, ProviderHealthOut

router = APIRouter(tags=["providers"])


@router.get("/providers/health", response_model=list[ProviderHealthOut])
async def providers_health(request: Request):
    """Each provider's recent success rate and circuit-breaker state."""
    routing = request.app.state.router
    window = request.app.state.settings.breaker_window_seconds
    out = []
    try:
        for name, impl in sorted(request.app.state.providers.items()):
            h = await routing.health.snapshot(name)
            out.append(
                {
                    "name": name,
                    "currencies": sorted(impl.currencies),
                    "circuit": (await routing.breaker.state(name)).value,
                    "retry_after_seconds": await routing.breaker.retry_after(name),
                    "window_seconds": window,
                    "calls": h.calls,
                    "failures": h.failures,
                    "success_rate": round(h.score, 3) if h.calls else None,
                    "avg_latency_ms": h.avg_latency_ms,
                }
            )
    except (RedisError, OSError):
        raise HTTPException(503, "Health data is unavailable") from None
    return out


def _admin(request: Request, token: str | None) -> None:
    """Active only with ADMIN_ENABLED and an ADMIN_TOKEN. Otherwise it looks absent (404)."""
    settings = request.app.state.settings
    if not (settings.admin_enabled and settings.admin_token):
        raise HTTPException(404, "Not Found")
    if not token or not hmac.compare_digest(token, settings.admin_token):
        raise HTTPException(401, "Bad admin token")


@router.post("/admin/providers/{name}")
async def control_provider(
    request: Request,
    name: str,
    payload: ProviderControl,
    x_admin_token: Annotated[str | None, Header()] = None,
):
    """Demo switch: make the mock provider slow, flaky or down, to watch failover happen."""
    _admin(request, x_admin_token)
    impl = request.app.state.providers.get(name)
    if impl is None:
        raise HTTPException(404, f"No provider named {name}")
    if not isinstance(impl, MockProvider):
        raise HTTPException(422, "Only mock providers can be controlled")
    if payload.down is not None:
        impl.down = payload.down
    if payload.failure_rate is not None:
        impl.failure_rate = payload.failure_rate
    if payload.latency_ms is not None:
        impl.latency_ms = payload.latency_ms
    return {
        "name": name,
        "down": impl.down,
        "failure_rate": impl.failure_rate,
        "latency_ms": impl.latency_ms,
    }

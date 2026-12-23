"""Small helpers shared by the real provider adapters."""

import httpx

from conduit.providers.base import ProviderResult


def _outcome(response: httpx.Response) -> tuple[dict | None, ProviderResult | None]:
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code >= 500 or response.status_code == 429:
        return None, ProviderResult(
            False,
            error_code=f"http_{response.status_code}",
            error_message="Provider error",
            soft=True,
            # A 5xx may have been processed; a 429 was refused before any work was done.
            ambiguous=response.status_code >= 500,
        )
    if response.status_code >= 400:
        err = body.get("error", {}) if isinstance(body, dict) else {}
        code = err.get("decline_code") or err.get("code") or f"http_{response.status_code}"
        message = err.get("message") or err.get("description")
        return None, ProviderResult(False, error_code=str(code), error_message=message)
    return body, None


def _unreachable(exc: httpx.HTTPError) -> ProviderResult:
    return ProviderResult(
        False,
        error_code="provider_unreachable",
        error_message=str(exc),
        soft=True,
        ambiguous=True,
    )


async def send(
    client: httpx.AsyncClient, path: str, **kwargs
) -> tuple[dict | None, ProviderResult | None]:
    """POST and sort the outcome: (json, None) on success, (None, failure) otherwise.

    Timeouts, connection errors, 429 and 5xx are soft failures. A 4xx is a real refusal.
    """
    try:
        response = await client.post(path, **kwargs)
    except httpx.HTTPError as exc:
        return None, _unreachable(exc)
    return _outcome(response)


async def fetch(
    client: httpx.AsyncClient, path: str, params: dict
) -> tuple[dict | None, ProviderResult | None]:
    """GET with the same sorting as send. Used to read a provider's reports."""
    try:
        response = await client.get(path, params=params)
    except httpx.HTTPError as exc:
        return None, _unreachable(exc)
    return _outcome(response)

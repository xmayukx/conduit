"""API keys, one per caller.

API_KEYS is "name:scope:key" entries separated by commas. A `read` key may look; a `write`
key may also create, capture, cancel and refund payments. With API_KEYS empty the API is
open, which is only fit for a local demo. Webhooks are not covered: providers sign those.
"""

import hmac
import re
from dataclasses import dataclass

from fastapi import HTTPException, Request

SCOPES = ("read", "write")
NAME = re.compile(r"[a-z0-9-]{1,32}")
MIN_KEY_LENGTH = 16
# Visible ASCII only, so that every accepted key arrives in a header exactly as written.
KEY = re.compile(rf"[!-~]{{{MIN_KEY_LENGTH},}}")


@dataclass(frozen=True)
class Caller:
    name: str
    scope: str
    key: str


def parse_api_keys(raw: str) -> tuple[Caller, ...]:
    """Fails at startup on anything odd: a half-read list must not leave the API open."""
    callers: list[Caller] = []
    for number, entry in enumerate(filter(None, (e.strip() for e in raw.split(","))), 1):
        parts = entry.split(":", 2)
        # The entry itself is never put in the message: it holds the secret.
        if len(parts) != 3:
            raise ValueError(f"API_KEYS entry {number} is not name:scope:key")
        name, scope, key = parts
        if not NAME.fullmatch(name) or scope not in SCOPES or not KEY.fullmatch(key):
            raise ValueError(
                f"API_KEYS entry {number}: the name is a-z, 0-9 or -, the scope is read or "
                f"write, and the key has at least {MIN_KEY_LENGTH} characters, visible ASCII without spaces"
            )
        callers.append(Caller(name, scope, key))
    if len({c.name for c in callers}) != len(callers) or len({c.key for c in callers}) != len(
        callers
    ):
        raise ValueError("API_KEYS has a name or a key twice")
    return tuple(callers)


async def authorize(request: Request) -> None:
    """Any valid key. For routes that only read, or that also ask for the admin token."""
    _identify(request)


async def authorize_payments(request: Request) -> None:
    """Payment routes: anything but a read needs a write key.

    Attached to the router, not worked out from the URL, which a proxy prefix would change.
    """
    caller = _identify(request)
    if caller and request.method not in ("GET", "HEAD") and caller.scope != "write":
        raise HTTPException(403, "This API key may only read")


def _identify(request: Request) -> Caller | None:
    callers: tuple[Caller, ...] = request.app.state.callers
    if not callers:
        return None
    scheme, _, key = request.headers.get("Authorization", "").partition(" ")
    offered = key.strip().encode()
    caller = next((c for c in callers if hmac.compare_digest(offered, c.key.encode())), None)
    if scheme.lower() != "bearer" or caller is None:
        raise HTTPException(401, "Missing or wrong API key", {"WWW-Authenticate": "Bearer"})
    request.state.caller = caller.name
    return caller

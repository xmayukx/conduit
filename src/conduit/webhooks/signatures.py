"""Check that a webhook really came from the provider. Compare in constant time."""

import hashlib
import hmac
import time


def verify_stripe(
    body: bytes, header: str, secret: str, *, tolerance: int = 300, now: float | None = None
) -> bool:
    """Header looks like `t=1700000000,v1=<hex>`; signed payload is `{t}.{body}`."""
    parts = dict(p.split("=", 1) for p in header.split(",") if "=" in p)
    timestamp = parts.get("t")
    if not timestamp or not timestamp.isdigit():
        return False
    # Stripe may send several v1 values while a secret is being rolled.
    candidates = [
        v for k, v in (p.split("=", 1) for p in header.split(",") if "=" in p) if k == "v1"
    ]
    signed = f"{timestamp}.".encode() + body
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, c) for c in candidates):
        return False
    return abs((now if now is not None else time.time()) - int(timestamp)) <= tolerance


def verify_razorpay(body: bytes, header: str, secret: str) -> bool:
    """Header is the hex HMAC-SHA256 of the raw body."""
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header or "")

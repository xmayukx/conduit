"""Fill a running Conduit API with sample payments on the mock provider.

    make seed                    # against http://localhost:8000
    API_URL=http://host:8000 uv run python scripts/seed.py

It only uses the public API and the mock provider, so no real keys are touched. Run it more
than once and you get more payments: every run uses fresh idempotency keys.
"""

import os
import random
import uuid

import httpx

API_URL = os.environ.get("API_URL", "http://localhost:8000").rstrip("/")

# (amount in minor units, currency, what to do after authorizing)
PLAN = [
    (129_99, "USD", "refund_all"),
    (49_00, "USD", "refund_part"),
    (250_00, "USD", "capture"),
    (19_99, "USD", "capture"),
    (75_00, "USD", "cancel"),
    (10_00, "USD", "leave"),
    (1_499_00, "INR", "capture"),
    (500_00, "INR", "refund_part"),
    (899_50, "INR", "cancel"),
    (2_000_00, "INR", "leave"),
]


def main() -> None:
    random.seed()
    key = os.environ.get("CONDUIT_API_KEY")  # a write key, if the API asks for one
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    with httpx.Client(base_url=API_URL, timeout=15, headers=headers) as api:

        def call(method: str, path: str, **kw):
            r = api.request(method, path, **kw)
            r.raise_for_status()
            return r.json()

        for amount, currency, action in PLAN:
            payment = call(
                "POST",
                "/payments",
                headers={"Idempotency-Key": f"seed-{uuid.uuid4()}"},
                json={
                    "amount": amount,
                    "currency": currency.lower(),
                    "provider": "mock",
                    "description": f"sample ({action})",
                },
            )
            pid = payment["id"]
            if action == "cancel":
                call("POST", f"/payments/{pid}/cancel")
            elif action != "leave":
                call("POST", f"/payments/{pid}/capture")
                if action == "refund_part":
                    call("POST", f"/payments/{pid}/refund", json={"amount": amount // 3})
                elif action == "refund_all":
                    call("POST", f"/payments/{pid}/refund", json={})
            print(f"{pid}  {amount / 100:>9.2f} {currency}  {action}")
    print(f"\n{len(PLAN)} sample payments added at {API_URL}")


if __name__ == "__main__":
    main()

"""A pretend Stripe for the benchmark rig. It answers the few calls Conduit makes.

It is not Stripe: it has no cards, no 3D Secure, no declines. It exists so a load test can hit
a provider that is (a) fast and steady, so the numbers measure Conduit and not the internet, and
(b) on a network hop that Toxiproxy can cut, slow down or break. It never sees a real key.

It counts what it created, so a test can compare "payments Conduit says it made" with
"payments the provider actually made". The two must match exactly.
"""

import asyncio
import itertools
import os
from urllib.parse import parse_qsl

from fastapi import FastAPI, Request

LATENCY = float(os.environ.get("FAKE_LATENCY_MS", "25")) / 1000
app = FastAPI()
_ids = itertools.count(1)
_memo: dict[str, dict] = {}  # Idempotency-Key -> first answer, like Stripe
stats = {"payment_intents_created": 0, "captured": 0, "refunds": 0, "canceled": 0}


async def form_of(request: Request) -> dict[str, str]:
    return dict(parse_qsl((await request.body()).decode()))


async def respond(request: Request, make) -> dict:
    await asyncio.sleep(LATENCY)
    key = request.headers.get("idempotency-key")
    if key and key in _memo:
        return _memo[key]
    body = make()
    if key:
        _memo[key] = body
    return body


@app.post("/v1/payment_intents")
async def create(request: Request):
    form = await form_of(request)

    def make():
        stats["payment_intents_created"] += 1
        return {
            "id": f"pi_fake_{next(_ids)}",
            "status": "requires_capture",
            "amount": int(form["amount"]),
            "currency": form["currency"],
        }

    return await respond(request, make)


@app.post("/v1/payment_intents/{pi}/capture")
async def capture(pi: str, request: Request):
    def make():
        stats["captured"] += 1
        return {"id": pi, "status": "succeeded"}

    return await respond(request, make)


@app.post("/v1/payment_intents/{pi}/cancel")
async def cancel(pi: str, request: Request):
    def make():
        stats["canceled"] += 1
        return {"id": pi, "status": "canceled"}

    return await respond(request, make)


@app.post("/v1/refunds")
async def refund(request: Request):
    form = await form_of(request)

    def make():
        stats["refunds"] += 1
        return {
            "id": f"re_fake_{next(_ids)}",
            "status": "succeeded",
            "payment_intent": form["payment_intent"],
        }

    return await respond(request, make)


@app.get("/_stats")
async def get_stats():
    return stats

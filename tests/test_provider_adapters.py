import json
from urllib.parse import parse_qs

import httpx
import pytest

from conduit.providers.razorpay import RazorpayProvider
from conduit.providers.stripe import StripeProvider


def stripe_with(handler):
    return StripeProvider("sk_test_x", transport=httpx.MockTransport(handler))


def razorpay_with(handler):
    return RazorpayProvider("rzp_test_x", "secret", transport=httpx.MockTransport(handler))


def test_live_keys_are_refused():
    with pytest.raises(ValueError):
        StripeProvider("sk_live_abc")
    with pytest.raises(ValueError):
        RazorpayProvider("rzp_live_abc", "s")


async def test_stripe_authorize_holds_money_and_sends_idempotency_key():
    seen = {}

    def handler(request):
        seen["path"], seen["key"] = request.url.path, request.headers["Idempotency-Key"]
        seen["form"] = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        seen["auth"] = request.headers["Authorization"]
        return httpx.Response(200, json={"id": "pi_1", "status": "requires_capture"})

    r = await stripe_with(handler).authorize(
        payment_id="pay_1", amount=1299, currency="USD", idempotency_key="pay_1:authorize"
    )
    assert (r.ok, r.reference, r.pending) == (True, "pi_1", False)
    assert seen["path"] == "/v1/payment_intents"
    assert seen["key"] == "pay_1:authorize"
    assert seen["form"]["capture_method"] == "manual"
    assert seen["form"]["amount"] == "1299" and seen["form"]["currency"] == "usd"
    assert seen["form"]["metadata[payment_id]"] == "pay_1"
    assert seen["auth"].startswith("Basic ")


async def test_stripe_requires_action_fails_and_cancels_the_open_intent():
    calls = []

    def handler(request):
        calls.append((request.url.path, request.headers["Idempotency-Key"]))
        if request.url.path == "/v1/payment_intents":
            return httpx.Response(200, json={"id": "pi_3ds", "status": "requires_action"})
        return httpx.Response(200, json={"id": "pi_3ds", "status": "canceled"})

    r = await stripe_with(handler).authorize(
        payment_id="pay_1", amount=500, currency="USD", idempotency_key="pay_1:authorize"
    )
    assert (r.ok, r.error_code, r.soft) == (False, "unexpected_status_requires_action", False)
    assert calls[1] == ("/v1/payment_intents/pi_3ds/cancel", "pay_1:authorize:cleanup")


async def test_stripe_card_decline_is_a_hard_failure():
    def handler(request):
        return httpx.Response(
            402,
            json={
                "error": {
                    "code": "card_declined",
                    "decline_code": "insufficient_funds",
                    "message": "no",
                }
            },
        )

    r = await stripe_with(handler).authorize(
        payment_id="p", amount=1, currency="usd", idempotency_key="k"
    )
    assert (r.ok, r.error_code, r.soft) == (False, "insufficient_funds", False)


@pytest.mark.parametrize("status", [500, 503, 429])
async def test_stripe_server_errors_are_soft_failures(status):
    r = await stripe_with(lambda req: httpx.Response(status)).authorize(
        payment_id="p", amount=1, currency="usd", idempotency_key="k"
    )
    assert (r.ok, r.soft) == (False, True)


async def test_stripe_timeout_is_a_soft_failure():
    def handler(request):
        raise httpx.ConnectTimeout("slow")

    r = await stripe_with(handler).authorize(
        payment_id="p", amount=1, currency="usd", idempotency_key="k"
    )
    assert (r.ok, r.soft, r.error_code) == (False, True, "provider_unreachable")


async def test_stripe_capture_cancel_refund_paths():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        status = {"capture": "succeeded", "cancel": "canceled", "refunds": "succeeded"}[
            request.url.path.split("/")[-1]
        ]
        return httpx.Response(200, json={"id": "x", "status": status, "payment_intent": "pi_1"})

    p = stripe_with(handler)
    assert (
        await p.capture(
            payment_id="p", reference="pi_1", amount=5, currency="usd", idempotency_key="a"
        )
    ).ok
    assert (await p.cancel(payment_id="p", reference="pi_1", idempotency_key="b")).ok
    assert (await p.refund(payment_id="p", reference="pi_1", amount=5, idempotency_key="c")).ok
    assert calls == [
        "/v1/payment_intents/pi_1/capture",
        "/v1/payment_intents/pi_1/cancel",
        "/v1/refunds",
    ]


async def test_razorpay_authorize_creates_order_and_is_pending():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"id": "order_1", "status": "created"})

    r = await razorpay_with(handler).authorize(
        payment_id="pay_1", amount=50000, currency="inr", idempotency_key="k"
    )
    assert (r.ok, r.reference, r.pending) == (True, "order_1", True)
    assert seen["body"] == {
        "amount": 50000,
        "currency": "INR",
        "receipt": "pay_1",
        "notes": {"payment_id": "pay_1"},
    }


async def test_razorpay_capture_needs_currency_and_amount():
    seen = {}

    def handler(request):
        seen["path"], seen["body"] = request.url.path, json.loads(request.content)
        return httpx.Response(200, json={"id": "pay_rzp", "status": "captured"})

    r = await razorpay_with(handler).capture(
        payment_id="p", reference="pay_rzp", amount=500, currency="inr", idempotency_key="k"
    )
    assert r.ok
    assert seen["path"] == "/v1/payments/pay_rzp/capture"
    assert seen["body"] == {"amount": 500, "currency": "INR"}


async def test_razorpay_cancel_says_it_is_unsupported():
    r = await razorpay_with(lambda req: httpx.Response(500)).cancel(
        payment_id="p", reference="pay_rzp", idempotency_key="k"
    )
    assert (r.ok, r.error_code) == (False, "cancel_not_supported")


async def test_razorpay_bad_request_is_a_hard_failure():
    def handler(request):
        return httpx.Response(
            400, json={"error": {"code": "BAD_REQUEST_ERROR", "description": "bad"}}
        )

    r = await razorpay_with(handler).refund(
        payment_id="p", reference="pay_rzp", amount=1, idempotency_key="k"
    )
    assert (r.ok, r.error_code, r.soft) == (False, "BAD_REQUEST_ERROR", False)


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ("succeeded", "captured"),
        ("requires_capture", "held"),
        ("canceled", "released"),
        ("processing", "unknown"),
    ],
)
async def test_stripe_says_where_the_money_is(status, state):
    body = {"id": "pi_1", "status": status, "amount": 1000, "amount_received": 1000}
    p = stripe_with(lambda req: httpx.Response(200, json=body))
    assert await p.capture_state(reference="pi_1") == state


@pytest.mark.parametrize(
    ("status", "state"),
    [("captured", "captured"), ("authorized", "held"), ("failed", "released")],
)
async def test_razorpay_says_where_the_money_is(status, state):
    p = razorpay_with(lambda req: httpx.Response(200, json={"id": "pay_1", "status": status}))
    assert await p.capture_state(reference="pay_1") == state


async def test_a_provider_that_cannot_answer_is_unknown():
    down = stripe_with(lambda req: httpx.Response(500))
    assert await down.capture_state(reference="pi_1") == "unknown"


async def test_stripe_capture_sends_no_idempotency_key():
    seen = {}

    def handler(request):
        seen["key"] = request.headers.get("Idempotency-Key")
        return httpx.Response(200, json={"id": "pi_1", "status": "succeeded"})

    await stripe_with(handler).capture(
        payment_id="p", reference="pi_1", amount=5, currency="usd", idempotency_key="a"
    )
    assert seen["key"] is None


async def test_a_partial_stripe_capture_is_not_taken_for_the_full_amount():
    body = {"id": "pi_1", "status": "succeeded", "amount": 1000, "amount_received": 500}
    p = stripe_with(lambda req: httpx.Response(200, json=body))
    assert await p.capture_state(reference="pi_1") == "unknown"


@pytest.mark.parametrize(("captured", "state"), [(True, "captured"), (False, "released")])
async def test_a_refunded_razorpay_payment_counts_only_if_it_was_captured(captured, state):
    body = {"id": "pay_1", "status": "refunded", "captured": captured}
    p = razorpay_with(lambda req: httpx.Response(200, json=body))
    assert await p.capture_state(reference="pay_1") == state


async def test_providers_say_how_much_they_gave_back():
    stripe = stripe_with(
        lambda req: httpx.Response(200, json={"latest_charge": {"amount_refunded": 300}})
    )
    razorpay = razorpay_with(lambda req: httpx.Response(200, json={"amount_refunded": 300}))
    assert await stripe.refunded_total(reference="pi_1") == 300
    assert await razorpay.refunded_total(reference="pay_1") == 300
    silent = stripe_with(lambda req: httpx.Response(500))
    assert await silent.refunded_total(reference="pi_1") is None

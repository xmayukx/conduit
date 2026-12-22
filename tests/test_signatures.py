import hashlib
import hmac

from conduit.webhooks.signatures import verify_razorpay, verify_stripe

BODY = b'{"id":"evt_1"}'
SECRET = "whsec_test"


def stripe_header(body=BODY, secret=SECRET, t=1_700_000_000):
    sig = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={sig}"


def test_stripe_valid():
    assert verify_stripe(BODY, stripe_header(), SECRET, now=1_700_000_100)


def test_stripe_tampered_body():
    assert not verify_stripe(b'{"id":"evt_2"}', stripe_header(), SECRET, now=1_700_000_100)


def test_stripe_wrong_secret():
    assert not verify_stripe(BODY, stripe_header(secret="other"), SECRET, now=1_700_000_100)


def test_stripe_stale_timestamp_rejected():
    assert not verify_stripe(BODY, stripe_header(), SECRET, now=1_700_000_000 + 301)


def test_stripe_garbage_header():
    for h in ["", "nonsense", "t=abc,v1=00", "v1=00"]:
        assert not verify_stripe(BODY, h, SECRET, now=1_700_000_000)


def test_stripe_accepts_any_of_several_v1():
    good = stripe_header().split(",v1=")[1]
    assert verify_stripe(BODY, f"t=1700000000,v1=bad,v1={good}", SECRET, now=1_700_000_000)


def test_razorpay():
    sig = hmac.new(b"s", BODY, hashlib.sha256).hexdigest()
    assert verify_razorpay(BODY, sig, "s")
    assert not verify_razorpay(BODY, sig, "other")
    assert not verify_razorpay(BODY, "", "s")

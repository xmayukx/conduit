"""Provider reports: what each provider says it did, in one common shape."""

from datetime import UTC, datetime, timedelta

import fakeredis
import httpx
import pytest

from conduit.providers import razorpay as razorpay_module
from conduit.providers import stripe as stripe_module
from conduit.providers.base import PaymentProvider, ProviderRecord, ReportUnavailable
from conduit.providers.mock import MockProvider
from conduit.providers.mock_store import MemoryMockStore, RedisMockStore
from conduit.providers.razorpay import RazorpayProvider
from conduit.providers.stripe import StripeProvider

NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
WINDOW = {"since": NOW - timedelta(days=1), "until": NOW}
TS = int(NOW.timestamp()) - 60


def stripe_with(handler):
    return StripeProvider("sk_test_x", transport=httpx.MockTransport(handler))


def razorpay_with(handler):
    return RazorpayProvider("rzp_test_x", "secret", transport=httpx.MockTransport(handler))


def intent(id_, status="requires_capture", amount=1000, charge=None, **extra):
    return {
        "id": id_,
        "status": status,
        "amount": amount,
        "currency": "usd",
        "created": TS,
        "metadata": {"payment_id": f"pay_{id_}"},
        "latest_charge": charge,
        **extra,
    }


def rzp(id_, status="captured", amount=5000, **extra):
    return {
        "id": id_,
        "status": status,
        "amount": amount,
        "currency": "INR",
        "created_at": TS,
        "order_id": f"order_{id_}",
        "amount_refunded": 0,
        "notes": [],
        **extra,
    }


# --- Stripe ------------------------------------------------------------------------------


async def test_stripe_report_maps_every_status_to_the_common_words():
    items = [
        intent("pi_a", "requires_capture"),
        intent("pi_b", "succeeded"),
        intent("pi_c", "canceled"),
        intent("pi_d", "requires_payment_method"),
        intent("pi_e", "requires_action"),
        intent("pi_f", "processing"),
    ]
    provider = stripe_with(lambda r: httpx.Response(200, json={"data": items, "has_more": False}))
    got = {r.reference: r.status for r in await provider.report(**WINDOW)}
    assert got == {
        "pi_a": "authorized",
        "pi_b": "captured",
        "pi_c": "canceled",
        "pi_d": "incomplete",
        "pi_e": "incomplete",
        "pi_f": "incomplete",
    }


async def test_stripe_report_reads_amounts_refunds_currency_and_our_payment_id():
    charge = {"amount_refunded": 400}
    provider = stripe_with(
        lambda r: httpx.Response(
            200,
            json={"data": [intent("pi_1", "succeeded", 1000, charge)], "has_more": False},
        )
    )
    (record,) = await provider.report(**WINDOW)
    assert record == ProviderRecord(
        reference="pi_1",
        amount=1000,
        currency="USD",
        status="captured",
        refunded_amount=400,
        payment_id="pay_pi_1",
        created_at=datetime.fromtimestamp(TS, UTC),
    )


async def test_stripe_report_without_our_metadata_or_charge_still_parses():
    odd = intent("pi_x", "succeeded")
    odd["metadata"] = {}
    odd["latest_charge"] = "ch_not_expanded"  # an id instead of an object
    provider = stripe_with(lambda r: httpx.Response(200, json={"data": [odd], "has_more": False}))
    (record,) = await provider.report(**WINDOW)
    assert record.payment_id is None and record.refunded_amount == 0


async def test_stripe_report_asks_for_the_window_and_follows_every_page():
    seen = []

    def handler(request):
        params = dict(request.url.params)
        seen.append(params)
        if "starting_after" not in params:
            return httpx.Response(
                200, json={"data": [intent("pi_1"), intent("pi_2")], "has_more": True}
            )
        assert params["starting_after"] == "pi_2"  # continues from the last one it saw
        return httpx.Response(200, json={"data": [intent("pi_3")], "has_more": False})

    records = await stripe_with(handler).report(**WINDOW)
    assert [r.reference for r in records] == ["pi_1", "pi_2", "pi_3"]
    assert seen[0]["created[gte]"] == str(int(WINDOW["since"].timestamp()))
    assert seen[0]["created[lte]"] == str(int(WINDOW["until"].timestamp()))
    assert seen[0]["expand[]"] == "data.latest_charge"


@pytest.mark.parametrize("status", [500, 503, 429])
async def test_stripe_report_that_fails_is_an_error_not_an_empty_list(status):
    provider = stripe_with(lambda r: httpx.Response(status, json={}))
    with pytest.raises(ReportUnavailable) as exc:
        await provider.report(**WINDOW)
    assert exc.value.code == f"http_{status}"


async def test_stripe_report_failing_on_a_later_page_does_not_return_the_first():
    def handler(request):
        if "starting_after" in request.url.params:
            return httpx.Response(500, json={})
        return httpx.Response(200, json={"data": [intent("pi_1")], "has_more": True})

    with pytest.raises(ReportUnavailable):
        await stripe_with(handler).report(**WINDOW)


async def test_stripe_report_unreachable_and_bad_key_are_errors():
    def down(request):
        raise httpx.ConnectError("no route")

    with pytest.raises(ReportUnavailable) as exc:
        await stripe_with(down).report(**WINDOW)
    assert exc.value.code == "provider_unreachable"

    denied = stripe_with(
        lambda r: httpx.Response(401, json={"error": {"code": "invalid_api_key", "message": "no"}})
    )
    with pytest.raises(ReportUnavailable) as exc:
        await denied.report(**WINDOW)
    assert exc.value.code == "invalid_api_key"


async def test_stripe_report_too_big_to_read_fails_loudly(monkeypatch):
    monkeypatch.setattr(stripe_module, "MAX_PAGES", 2)
    provider = stripe_with(
        lambda r: httpx.Response(200, json={"data": [intent("pi_1")], "has_more": True})
    )
    with pytest.raises(ReportUnavailable) as exc:
        await provider.report(**WINDOW)
    assert exc.value.code == "too_many_records"


# --- Razorpay ----------------------------------------------------------------------------


async def test_razorpay_report_maps_statuses_and_keeps_the_order_id_as_an_alias():
    items = [
        rzp("pay_1", "created"),
        rzp("pay_2", "authorized"),
        rzp("pay_3", "captured"),
        rzp("pay_4", "failed"),
        rzp("pay_5", "refunded", amount_refunded=5000),
    ]
    provider = razorpay_with(
        lambda r: httpx.Response(200, json={"entity": "collection", "items": items})
    )
    records = {r.reference: r for r in await provider.report(**WINDOW)}
    assert {k: v.status for k, v in records.items()} == {
        "pay_1": "incomplete",
        "pay_2": "authorized",
        "pay_3": "captured",
        "pay_4": "incomplete",
        "pay_5": "captured",
    }
    assert records["pay_3"].aliases == ("order_pay_3",)
    assert records["pay_5"].refunded_amount == 5000
    assert records["pay_5"].currency == "INR"


async def test_razorpay_notes_may_be_an_empty_list_or_hold_our_payment_id():
    items = [rzp("pay_1", notes=[]), rzp("pay_2", notes={"payment_id": "pay_mine"})]
    provider = razorpay_with(lambda r: httpx.Response(200, json={"items": items}))
    got = {r.reference: r.payment_id for r in await provider.report(**WINDOW)}
    assert got == {"pay_1": None, "pay_2": "pay_mine"}


async def test_razorpay_report_pages_with_skip_until_a_short_page(monkeypatch):
    monkeypatch.setattr(razorpay_module, "PAGE_SIZE", 2)
    skips = []

    def handler(request):
        params = dict(request.url.params)
        skips.append(int(params["skip"]))
        assert params["count"] == "2"
        assert params["from"] == str(int(WINDOW["since"].timestamp()))
        pages = {0: [rzp("pay_1"), rzp("pay_2")], 2: [rzp("pay_3")]}
        return httpx.Response(200, json={"items": pages[int(params["skip"])]})

    records = await razorpay_with(handler).report(**WINDOW)
    assert [r.reference for r in records] == ["pay_1", "pay_2", "pay_3"]
    assert skips == [0, 2]


async def test_razorpay_report_failure_is_an_error_not_an_empty_list():
    with pytest.raises(ReportUnavailable) as exc:
        await razorpay_with(lambda r: httpx.Response(502, json={})).report(**WINDOW)
    assert exc.value.code == "http_502"


async def test_razorpay_report_too_big_to_read_fails_loudly(monkeypatch):
    monkeypatch.setattr(razorpay_module, "PAGE_SIZE", 1)
    monkeypatch.setattr(razorpay_module, "MAX_PAGES", 3)
    provider = razorpay_with(lambda r: httpx.Response(200, json={"items": [rzp("pay_1")]}))
    with pytest.raises(ReportUnavailable) as exc:
        await provider.report(**WINDOW)
    assert exc.value.code == "too_many_records"


# --- Mock --------------------------------------------------------------------------------


async def authorize(mock, payment_id="pay_1", amount=1000, currency="USD"):
    return await mock.authorize(
        payment_id=payment_id, amount=amount, currency=currency, idempotency_key="k"
    )


def around_now():
    now = datetime.now(UTC)
    return {"since": now - timedelta(minutes=5), "until": now + timedelta(minutes=5)}


async def test_mock_keeps_books_through_the_whole_life_of_a_payment():
    mock = MockProvider()
    ref = (await authorize(mock)).reference
    (rec,) = await mock.report(**around_now())
    assert (rec.reference, rec.amount, rec.currency, rec.status) == (ref, 1000, "USD", "authorized")
    assert rec.payment_id == "pay_1"

    await mock.capture(
        payment_id="pay_1", reference=ref, amount=1000, currency="USD", idempotency_key="k"
    )
    assert (await mock.report(**around_now()))[0].status == "captured"

    await mock.refund(payment_id="pay_1", reference=ref, amount=300, idempotency_key="k")
    await mock.refund(payment_id="pay_1", reference=ref, amount=200, idempotency_key="k2")
    assert (await mock.report(**around_now()))[0].refunded_amount == 500


async def test_mock_cancel_is_recorded():
    mock = MockProvider()
    ref = (await authorize(mock)).reference
    await mock.cancel(payment_id="pay_1", reference=ref, idempotency_key="k")
    assert (await mock.report(**around_now()))[0].status == "canceled"


async def test_mock_refusals_and_outages_leave_nothing_in_the_books():
    down = MockProvider()
    down.down = True
    assert not (await authorize(down)).ok
    declining = MockProvider(failure_rate=1.0)
    assert not (await authorize(declining)).ok
    assert await down.report(**around_now()) == []
    assert await declining.report(**around_now()) == []


async def test_mock_failed_capture_does_not_change_the_books():
    mock = MockProvider()
    ref = (await authorize(mock)).reference
    mock.down = True
    await mock.capture(
        payment_id="pay_1", reference=ref, amount=1000, currency="USD", idempotency_key="k"
    )
    assert (await mock.report(**around_now()))[0].status == "authorized"


async def test_mock_report_only_covers_the_window():
    mock = MockProvider()
    await authorize(mock)
    long_ago = {"since": NOW - timedelta(days=3), "until": NOW - timedelta(days=2)}
    assert await mock.report(**long_ago) == []


async def test_a_mistake_planted_in_the_books_shows_up_in_the_report():
    store = MemoryMockStore()
    mock = MockProvider(store=store)
    ref = (await authorize(mock)).reference
    (rec,) = await store.all()
    await store.put(ProviderRecord(**{**rec.__dict__, "amount": 999}))
    assert (await mock.report(**around_now()))[0].amount == 999
    await store.delete(ref)
    assert await mock.report(**around_now()) == []


async def test_redis_books_are_shared_between_two_mock_instances():
    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    api, job = MockProvider(store=RedisMockStore(redis)), MockProvider(store=RedisMockStore(redis))
    ref = (await authorize(api)).reference
    await api.capture(
        payment_id="pay_1", reference=ref, amount=1000, currency="USD", idempotency_key="k"
    )
    (rec,) = await job.report(**around_now())  # a different object, a different "process"
    assert (rec.reference, rec.status, rec.payment_id) == (ref, "captured", "pay_1")
    assert rec.created_at is not None and rec.aliases == ()


async def test_redis_books_failing_never_break_the_mock():
    import redis.exceptions as rx

    class Down:
        async def hget(self, *a):
            raise rx.ConnectionError("down")

        hset = hdel = hvals = hget

    mock = MockProvider(store=RedisMockStore(Down()))
    result = await authorize(mock)
    assert result.ok  # the payment still works; only the books are missing
    assert await mock.report(**around_now()) == []


async def test_a_provider_without_a_report_says_so():
    class Bare(MockProvider):
        report = PaymentProvider.report

    with pytest.raises(ReportUnavailable) as exc:
        await Bare().report(**WINDOW)
    assert exc.value.code == "report_not_supported"


def test_the_stripe_address_can_be_changed_for_the_benchmark_rig_and_defaults_to_stripe():
    from fakeredis import FakeAsyncRedis

    from conduit.config import Settings
    from conduit.providers.registry import build_registry

    redis = FakeAsyncRedis(decode_responses=True)
    default = build_registry(Settings(stripe_secret_key="sk_test_x"), redis)["stripe"]
    assert str(default._client.base_url).startswith("https://api.stripe.com")
    rig = build_registry(
        Settings(stripe_secret_key="sk_test_x", stripe_base_url="http://toxiproxy:22000"), redis
    )["stripe"]
    assert str(rig._client.base_url).startswith("http://toxiproxy:22000")


def test_the_provider_deadline_comes_from_settings():
    import fakeredis

    from conduit.config import Settings
    from conduit.providers.registry import build_registry

    redis = fakeredis.FakeAsyncRedis(decode_responses=True)
    s = Settings(
        stripe_secret_key="sk_test_x",
        razorpay_key_id="rzp_test_x",
        razorpay_key_secret="s",
        provider_timeout_seconds=2.5,
    )
    reg = build_registry(s, redis)
    assert reg["stripe"]._client.timeout.read == 2.5
    assert reg["razorpay"]._client.timeout.read == 2.5
    assert Settings().provider_timeout_seconds == 3.0

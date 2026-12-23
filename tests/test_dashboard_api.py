"""The endpoints behind the dashboard: payment list, summary, reconciliation."""

import itertools
from datetime import UTC, datetime, timedelta

import fakeredis
import httpx
import pytest
from sqlalchemy import update

from conduit.config import Settings
from conduit.main import create_app
from conduit.models import (
    Payment,
    PaymentEvent,
    ReconciliationFinding,
    ReconciliationRun,
)

_keys = itertools.count()
TOKEN = {"X-Admin-Token": "secret"}


def build(sessionmaker, provider=None, **settings):
    settings.setdefault("outbox_publisher_enabled", False)
    settings.setdefault("webhook_worker_enabled", False)
    settings.setdefault("expiry_enabled", False)
    settings.setdefault("recon_settle_seconds", 0)
    app = create_app(
        Settings(**settings),
        redis=fakeredis.FakeAsyncRedis(decode_responses=True),
        provider=provider,
        sessionmaker=sessionmaker,
    )
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


@pytest.fixture
def api(sessionmaker, provider):
    return build(sessionmaker, provider)


@pytest.fixture
def admin_api(sessionmaker, provider):
    return build(sessionmaker, provider, admin_enabled=True, admin_token="secret")


async def pay(client, amount=1000, currency="usd", capture=False, refund=0):
    r = await client.post(
        "/payments",
        json={"amount": amount, "currency": currency},
        headers={"Idempotency-Key": f"k-{next(_keys)}"},
    )
    pid = r.json()["id"]
    if capture or refund:
        await client.post(f"/payments/{pid}/capture")
    if refund:
        await client.post(f"/payments/{pid}/refund", json={"amount": refund})
    return pid


# --- GET /payments ------------------------------------------------------------------------


async def test_the_list_is_newest_first_and_pages(api):
    ids = [await pay(api, 100 + i) for i in range(5)]
    page = (await api.get("/payments", params={"limit": 2})).json()
    assert page["total"] == 5 and (page["limit"], page["offset"]) == (2, 0)
    assert [p["id"] for p in page["items"]] == ids[::-1][:2]
    rest = (await api.get("/payments", params={"limit": 2, "offset": 2})).json()
    assert [p["id"] for p in rest["items"]] == ids[::-1][2:4]
    last = (await api.get("/payments", params={"limit": 2, "offset": 4})).json()
    assert [p["id"] for p in last["items"]] == ids[::-1][4:]


async def test_the_list_filters(api):
    a = await pay(api, 100, "usd")
    b = await pay(api, 200, "inr", capture=True)
    c = await pay(api, 300, "usd", capture=True)

    async def got(**params):
        return {p["id"] for p in (await api.get("/payments", params=params)).json()["items"]}

    assert await got(status="captured") == {b, c}
    assert await got(status="authorized") == {a}
    assert await got(currency="inr") == {b}
    assert await got(currency="USD") == {a, c}
    assert await got(provider="mock") == {a, b, c}
    assert await got(provider="stripe") == set()
    assert await got(status="captured", currency="usd") == {c}
    assert await got(q=a[4:10]) == {a}
    assert (await api.get("/payments", params={"status": "captured"})).json()["total"] == 2


async def test_a_search_with_wildcards_matches_them_literally(api):
    await pay(api)

    async def total(q):
        r = await api.get("/payments", params={"q": q})
        assert r.status_code == 200
        return r.json()["total"]

    assert await total("%") == 0  # a literal percent sign, which no id contains
    assert await total("\\") == 0
    assert await total("pay_") == 1
    assert await total("_ay") == 0  # "_" is not "any one character"


@pytest.mark.parametrize(
    "params",
    [{"status": "bogus"}, {"limit": 0}, {"limit": 101}, {"offset": -1}, {"currency": "usdx"}],
)
async def test_bad_list_parameters_are_refused(api, params):
    assert (await api.get("/payments", params=params)).status_code == 422


async def test_the_list_is_empty_on_a_new_system(api):
    assert (await api.get("/payments")).json() == {
        "items": [],
        "total": 0,
        "limit": 25,
        "offset": 0,
    }


async def test_a_payment_is_still_found_by_id_after_the_list_route_exists(api):
    pid = await pay(api)
    assert (await api.get(f"/payments/{pid}")).json()["id"] == pid


# --- GET /summary -------------------------------------------------------------------------


async def test_money_is_totalled_per_currency_and_never_mixed(api):
    await pay(api, 10_000, "usd", capture=True)
    await pay(api, 2_500, "usd", refund=1_000)
    await pay(api, 700_000, "inr", capture=True)
    await pay(api, 5_000, "usd")  # authorized only: not captured, so not volume
    s = (await api.get("/summary")).json()
    by = {c["currency"]: c for c in s["currencies"]}
    assert list(by) == ["INR", "USD"]
    assert (by["USD"]["volume"], by["USD"]["refunded"], by["USD"]["net"]) == (12_500, 1_000, 11_500)
    assert (by["USD"]["payments"], by["USD"]["captured_count"]) == (4 - 1, 2)  # INR is elsewhere
    assert (by["INR"]["volume"], by["INR"]["net"], by["INR"]["captured_count"]) == (
        700_000,
    ) * 2 + (1,)
    assert "total" not in s and all("total" not in c for c in s["currencies"])


async def test_success_rate_counts_only_payments_that_finished(api, provider):
    await pay(api, capture=True)
    await pay(api)  # authorized
    gone = await pay(api)
    await api.post(f"/payments/{gone}/cancel")  # canceled: neither a success nor a failure
    provider.failure_rate = 1.0
    await pay(api)
    provider.failure_rate = 0.0
    (usd,) = (await api.get("/summary")).json()["currencies"]
    assert (usd["failed"], usd["success_rate"]) == (1, round(2 / 3, 4))


async def test_success_rate_is_empty_when_nothing_finished(api, sessionmaker, provider):
    await pay(api)
    async with sessionmaker() as s:
        await s.execute(update(Payment).values(status="created"))
        await s.commit()
    (usd,) = (await api.get("/summary")).json()["currencies"]
    assert usd["success_rate"] is None


async def test_the_summary_only_looks_inside_the_window(api, sessionmaker):
    old = await pay(api, 100, capture=True)
    await pay(api, 200, capture=True)
    async with sessionmaker() as s:
        await s.execute(
            update(Payment)
            .where(Payment.id == old)
            .values(created_at=datetime.now(UTC) - timedelta(hours=30))
        )
        await s.commit()
    day = (await api.get("/summary", params={"hours": 24})).json()
    week = (await api.get("/summary", params={"hours": 168})).json()
    assert day["currencies"][0]["volume"] == 200
    assert week["currencies"][0]["volume"] == 300 and week["hours"] == 168


async def test_an_empty_system_has_an_empty_summary(api):
    s = (await api.get("/summary")).json()
    assert (s["currencies"], s["failovers"], s["reconciliation_open"]) == ([], 0, 0)


@pytest.mark.parametrize("hours", [0, -1, 24 * 90 + 1])
async def test_a_silly_window_is_refused(api, hours):
    assert (await api.get("/summary", params={"hours": hours})).status_code == 422


async def test_failovers_count_payments_that_another_provider_saved(api, sessionmaker):
    a, b = await pay(api), await pay(api)
    async with sessionmaker() as s:
        s.add(
            PaymentEvent(
                payment_id=a,
                from_status="created",
                to_status="authorized",
                detail="authorized by mock after stripe failed",
            )
        )
        s.add(  # another note on the same payment must not count it twice
            PaymentEvent(
                payment_id=a,
                from_status="created",
                to_status="authorized",
                detail="authorized by mock after razorpay failed",
            )
        )
        s.add(
            PaymentEvent(
                payment_id=b, from_status="created", to_status="created", detail="something else"
            )
        )
        await s.commit()
    assert (await api.get("/summary")).json()["failovers"] == 1


# --- reconciliation reads -----------------------------------------------------------------


async def seed(sessionmaker):
    now = datetime.now(UTC)
    async with sessionmaker() as s:
        runs = [
            ReconciliationRun(
                provider=p,
                window_start=now - timedelta(days=1),
                window_end=now,
                status=st,
                finished_at=now,
                records_seen=n,
                payments_checked=n,
                findings_open=0,
            )
            for p, st, n in [("mock", "ok", 1), ("stripe", "ok", 2), ("stripe", "failed", 3)]
        ]
        s.add_all(runs)
        await s.flush()
        for i, (prov, kind, status) in enumerate(
            [
                ("mock", "missing_at_provider", "open"),
                ("mock", "amount_mismatch", "open"),
                ("stripe", "amount_mismatch", "open"),
                ("stripe", "duplicate_hold", "reviewed"),
                ("stripe", "status_mismatch", "resolved"),
            ]
        ):
            s.add(
                ReconciliationFinding(
                    fingerprint=f"fp{i}",
                    provider=prov,
                    kind=kind,
                    payment_id=f"pay_{i}",
                    expected="e",
                    actual="a",
                    detail="d",
                    status=status,
                    first_run_id=runs[0].id,
                    last_run_id=runs[0].id,
                )
            )
        await s.commit()
    return runs


async def test_findings_default_to_open_and_filter(api, sessionmaker):
    await seed(sessionmaker)
    page = (await api.get("/reconciliation/findings")).json()
    assert page["total"] == 3 and {f["status"] for f in page["items"]} == {"open"}
    assert [f["id"] for f in page["items"]] == sorted(
        (f["id"] for f in page["items"]), reverse=True
    )

    async def total(**q):
        return (await api.get("/reconciliation/findings", params=q)).json()["total"]

    assert await total(status="all") == 5
    assert await total(status="reviewed") == 1
    assert await total(status="resolved") == 1
    assert await total(kind="amount_mismatch") == 2
    assert await total(provider="stripe", status="all") == 3
    assert await total(provider="stripe", kind="amount_mismatch") == 1
    assert (await api.get("/reconciliation/findings", params={"status": "x"})).status_code == 422
    one = (await api.get("/reconciliation/findings", params={"limit": 1, "offset": 1})).json()
    assert len(one["items"]) == 1 and one["total"] == 3


async def test_reconciliation_summary_counts_open_work_and_shows_each_providers_latest_run(
    api, sessionmaker
):
    await seed(sessionmaker)
    s = (await api.get("/reconciliation/summary")).json()
    assert (s["open"], s["reviewed"]) == (3, 1)
    assert s["by_kind"]["amount_mismatch"] == 2 and s["by_kind"]["missing_at_provider"] == 1
    assert s["by_kind"]["duplicate_hold"] == 0  # reviewed, so not open work
    assert len(s["by_kind"]) == 8  # every kind is listed, even at zero
    latest = {r["provider"]: (r["status"], r["records_seen"]) for r in s["last_runs"]}
    assert latest == {"mock": ("ok", 1), "stripe": ("failed", 3)}  # stripe: the newest run
    assert (await api.get("/summary")).json()["reconciliation_open"] == 3


async def test_runs_are_listed_newest_first(api, sessionmaker):
    runs = await seed(sessionmaker)
    got = (await api.get("/reconciliation/runs", params={"limit": 2})).json()
    assert [r["id"] for r in got] == [runs[2].id, runs[1].id]
    assert (await api.get("/reconciliation/runs", params={"limit": 0})).status_code == 422


async def test_an_empty_reconciliation_has_no_findings_and_every_kind_at_zero(api):
    s = (await api.get("/reconciliation/summary")).json()
    assert (s["open"], s["reviewed"], s["last_runs"]) == (0, 0, [])
    assert set(s["by_kind"].values()) == {0}
    assert (await api.get("/reconciliation/findings")).json()["total"] == 0


# --- reconciliation actions ---------------------------------------------------------------


async def test_actions_are_invisible_unless_the_admin_switch_is_on(api, sessionmaker):
    await seed(sessionmaker)
    assert (await api.post("/reconciliation/findings/1/review")).status_code == 404
    assert (await api.post("/reconciliation/runs")).status_code == 404
    assert (await api.post("/reconciliation/runs", headers=TOKEN)).status_code == 404


async def test_actions_refuse_a_missing_or_wrong_token(admin_api, sessionmaker):
    await seed(sessionmaker)
    for headers in ({}, {"X-Admin-Token": "nope"}):
        assert (
            await admin_api.post("/reconciliation/findings/1/review", headers=headers)
        ).status_code == 401
        assert (await admin_api.post("/reconciliation/runs", headers=headers)).status_code == 401
    got = (await admin_api.get("/reconciliation/findings", params={"status": "reviewed"})).json()
    assert got["total"] == 1  # nothing changed


async def test_reviewing_a_finding_stops_it_counting_as_open(admin_api, sessionmaker):
    await seed(sessionmaker)
    r = await admin_api.post("/reconciliation/findings/1/review", headers=TOKEN)
    assert r.status_code == 200 and r.json()["status"] == "reviewed"
    assert r.json()["reviewed_at"] is not None
    summary = (await admin_api.get("/reconciliation/summary")).json()
    assert (summary["open"], summary["reviewed"]) == (2, 2)
    again = await admin_api.post("/reconciliation/findings/1/review", headers=TOKEN)
    # The same moment (SQLite hands the time back without its "Z"; Postgres does not differ).
    assert again.status_code == 200
    assert again.json()["reviewed_at"].rstrip("Z") == r.json()["reviewed_at"].rstrip("Z")


async def test_a_resolved_or_missing_finding_cannot_be_reviewed(admin_api, sessionmaker):
    await seed(sessionmaker)
    assert (
        await admin_api.post("/reconciliation/findings/5/review", headers=TOKEN)
    ).status_code == 409
    assert (
        await admin_api.post("/reconciliation/findings/999/review", headers=TOKEN)
    ).status_code == 404


async def test_running_the_check_from_the_api_finds_a_planted_mistake(
    admin_api, sessionmaker, provider
):
    pid = await pay(admin_api)
    (rec,) = await provider.store.all()
    await provider.store.delete(rec.reference)
    r = await admin_api.post("/reconciliation/runs", headers=TOKEN)
    assert r.status_code == 200
    (result,) = r.json()
    assert (result["provider"], result["status"], result["findings_open"]) == ("mock", "ok", 1)
    (finding,) = (await admin_api.get("/reconciliation/findings")).json()["items"]
    assert (finding["kind"], finding["payment_id"]) == ("missing_at_provider", pid)


async def test_running_the_check_can_be_limited_to_named_providers(admin_api, sessionmaker):
    ok = await admin_api.post("/reconciliation/runs", headers=TOKEN, json={"providers": ["mock"]})
    assert [r["provider"] for r in ok.json()] == ["mock"]
    bad = await admin_api.post(
        "/reconciliation/runs", headers=TOKEN, json={"providers": ["mock", "nowhere"]}
    )
    assert bad.status_code == 422 and "nowhere" in bad.text

import fakeredis
import httpx
import pytest

from conduit.auth import parse_api_keys
from conduit.config import Settings
from conduit.main import create_app

GUARD, OTHER, VIEWER = "g" * 20, "o" * 20, "v" * 20
KEYS = f"guard:write:{GUARD},other:write:{OTHER},dashboard:read:{VIEWER}"


@pytest.fixture
async def api(sessionmaker, provider):
    app = create_app(
        Settings(api_keys=KEYS),
        redis=fakeredis.FakeAsyncRedis(decode_responses=True),
        provider=provider,
        sessionmaker=sessionmaker,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def bearer(key: str, idem: str | None = None) -> dict:
    headers = {"Authorization": f"Bearer {key}"}
    return {**headers, "Idempotency-Key": idem} if idem else headers


async def pay(api, key, idem, amount=1000):
    return await api.post(
        "/payments", json={"amount": amount, "currency": "usd"}, headers=bearer(key, idem)
    )


@pytest.mark.parametrize("path", ["/payments", "/summary", "/providers/health"])
async def test_reading_needs_a_key(api, path):
    assert (await api.get(path)).status_code == 401
    assert (await api.get(path, headers=bearer("x" * 20))).status_code == 401
    assert (await api.get(path, headers={"Authorization": VIEWER})).status_code == 401
    assert (await api.get(path, headers=bearer(VIEWER))).status_code == 200


async def test_a_refused_request_moves_no_money(api, provider):
    r = await api.post(
        "/payments", json={"amount": 1, "currency": "usd"}, headers={"Idempotency-Key": "a"}
    )
    assert r.status_code == 401
    assert provider.calls == []


@pytest.mark.parametrize("action", ["capture", "cancel", "refund"])
async def test_a_read_key_cannot_change_a_payment(api, provider, action):
    payment = (await pay(api, GUARD, "one")).json()
    before = list(provider.calls)
    r = await api.post(f"/payments/{payment['id']}/{action}", headers=bearer(VIEWER))
    assert r.status_code == 403
    assert (await pay(api, VIEWER, "two")).status_code == 403
    assert provider.calls == before


async def test_two_callers_can_use_the_same_idempotency_key(api):
    mine = await pay(api, GUARD, "order-1")
    theirs = await pay(api, OTHER, "order-1", amount=2000)
    assert (mine.status_code, theirs.status_code) == (201, 201)
    assert mine.json()["id"] != theirs.json()["id"]
    again = await pay(api, GUARD, "order-1")
    assert again.json()["id"] == mine.json()["id"]
    assert again.headers["Idempotent-Replayed"] == "true"


async def test_the_longest_idempotency_key_still_fits(api):
    assert (await pay(api, GUARD, "k" * 255)).status_code == 201


async def test_health_checks_and_webhooks_need_no_key(api):
    assert (await api.get("/healthz")).status_code == 200
    # Refused for its signature or missing setup, not for a missing API key.
    assert (await api.post("/webhooks/stripe", content=b"{}")).status_code != 401


@pytest.mark.parametrize(
    "raw",
    [
        "guard:write",
        "guard:admin:" + "k" * 20,
        "Guard:write:" + "k" * 20,
        "guard:write:short",
        "guard:write: " + "k" * 20,
        "guard:write:" + "é" * 20,
        f"a:write:{GUARD},a:read:{OTHER}",
        f"a:write:{GUARD},b:read:{GUARD}",
    ],
)
def test_a_bad_key_list_stops_the_app_without_printing_the_key(raw):
    with pytest.raises(ValueError) as e:
        parse_api_keys(raw)
    assert GUARD not in str(e.value) and "k" * 20 not in str(e.value)


def test_no_keys_means_no_callers():
    assert parse_api_keys("") == ()


async def test_a_path_prefix_does_not_let_a_read_key_pay(sessionmaker, provider):
    app = create_app(
        Settings(api_keys=KEYS),
        redis=fakeredis.FakeAsyncRedis(decode_responses=True),
        provider=provider,
        sessionmaker=sessionmaker,
    )
    transport = httpx.ASGITransport(app=app, root_path="/api")
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.post(
            "/api/payments",
            json={"amount": 1, "currency": "usd"},
            headers=bearer(VIEWER, "a"),
        )
    assert r.status_code == 403
    assert provider.calls == []


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
async def test_the_api_docs_are_off_when_keys_are_set(api, path):
    assert (await api.get(path)).status_code == 404

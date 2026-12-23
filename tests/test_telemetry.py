"""What Conduit reports about itself: /metrics numbers and trace spans."""

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import REGISTRY
from test_failover import Scripted, build, pay, trio

from conduit.models import OutboxEvent
from conduit.telemetry import setup_tracing


def sample(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.fixture
def make_client(sessionmaker):
    async def _make(providers, **settings):
        app = build(sessionmaker, providers, **settings)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        client.app = app
        return client

    return _make


@pytest.fixture
def delta():
    """How much a metric moved since the test began: the registry is shared by all tests."""
    start: dict = {}

    def read(name, **labels):
        key = (name, tuple(sorted(labels.items())))
        start.setdefault(key, sample(name, **labels))
        return sample(name, **labels) - start[key]

    return read


async def test_metrics_are_served_in_prometheus_text_form(make_client):
    client = await make_client(trio())
    r = await client.get("/metrics")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/plain")
    for name in (
        "conduit_http_requests_total",
        "conduit_provider_calls_total",
        "conduit_breaker_state",
    ):
        assert f"# TYPE {name}" in r.text


async def test_requests_are_counted_by_route_template_never_by_real_path(make_client, delta):
    client = await make_client(trio())
    labels = dict(method="GET", route="/payments/{payment_id}", status="2xx")
    delta("conduit_http_requests_total", **labels)  # take the starting points first
    delta("conduit_http_requests_total", **{**labels, "status": "4xx"})
    pid = (await pay(client)).json()["id"]
    await client.get(f"/payments/{pid}")
    await client.get(f"/payments/{pid}")
    assert delta("conduit_http_requests_total", **labels) == 2
    await client.get("/payments/pay_missing")
    assert (
        delta(
            "conduit_http_requests_total",
            method="GET",
            route="/payments/{payment_id}",
            status="4xx",
        )
        == 1
    )
    assert pid not in (await client.get("/metrics")).text


async def test_unknown_paths_share_one_label_so_scanners_cannot_flood_the_metrics(
    make_client, delta
):
    client = await make_client(trio())
    delta("conduit_http_requests_total", method="GET", route="unmatched", status="4xx")
    for i in range(3):
        await client.get(f"/nope/{i}")
    assert delta("conduit_http_requests_total", method="GET", route="unmatched", status="4xx") == 3


async def test_health_checks_and_metrics_scrapes_are_not_counted(make_client):
    client = await make_client(trio())
    for path in ("/healthz", "/readyz", "/metrics"):
        await client.get(path)
    text = (await client.get("/metrics")).text
    assert 'route="/healthz"' not in text and 'route="/metrics"' not in text


async def test_provider_calls_are_split_into_ok_declined_and_unavailable(make_client, delta):
    p = {"stripe": Scripted("stripe", ["down", "down", "decline"]), "mock": Scripted("mock")}
    client = await make_client(p)
    for name, outcome in (("stripe", "unavailable"), ("stripe", "declined"), ("mock", "ok")):
        delta("conduit_provider_calls_total", provider=name, outcome=outcome)
    delta("conduit_provider_call_duration_seconds_count", provider="stripe")
    await pay(client)  # stripe is down, mock takes it
    await pay(client)  # the same again
    await pay(client)  # stripe declines: a real "no", nobody else is asked
    assert delta("conduit_provider_calls_total", provider="stripe", outcome="unavailable") == 2
    assert delta("conduit_provider_calls_total", provider="stripe", outcome="declined") == 1
    assert delta("conduit_provider_calls_total", provider="mock", outcome="ok") == 2
    assert delta("conduit_provider_call_duration_seconds_count", provider="stripe") == 3


async def test_a_failover_is_counted_and_a_healthy_payment_is_not(make_client, delta):
    client = await make_client(trio(stripe=["down"]))
    delta("conduit_failovers_total", from_provider="stripe", to_provider="mock")
    await pay(client)
    assert delta("conduit_failovers_total", from_provider="stripe", to_provider="mock") == 1
    await pay(client)  # stripe answers this one itself
    assert delta("conduit_failovers_total", from_provider="stripe", to_provider="mock") == 1


async def test_a_failover_that_ends_in_a_decline_is_not_counted_as_saved(make_client, delta):
    client = await make_client(
        {"stripe": Scripted("stripe", ["down"]), "mock": Scripted("mock", ["decline"])}
    )
    delta("conduit_failovers_total", from_provider="stripe", to_provider="mock")
    assert (await pay(client)).json()["status"] == "failed"
    assert delta("conduit_failovers_total", from_provider="stripe", to_provider="mock") == 0


async def test_status_changes_are_counted(make_client, delta):
    client = await make_client(trio())
    for st in ("authorized", "captured", "failed"):
        delta("conduit_payment_status_changes_total", status=st)
    pid = (await pay(client)).json()["id"]
    await client.post(f"/payments/{pid}/capture")
    assert delta("conduit_payment_status_changes_total", status="authorized") == 1
    assert delta("conduit_payment_status_changes_total", status="captured") == 1
    assert delta("conduit_payment_status_changes_total", status="failed") == 0


async def test_breaker_state_and_trips_show_up_when_a_provider_is_cut_off(make_client, delta):
    client = await make_client(
        {"stripe": Scripted("stripe", ["down"] * 20), "mock": Scripted("mock")}
    )
    delta("conduit_breaker_trips_total", provider="stripe")
    assert 'conduit_breaker_state{provider="stripe"} 0.0' in (await client.get("/metrics")).text
    for _ in range(6):
        await pay(client)
    text = (await client.get("/metrics")).text
    assert 'conduit_breaker_state{provider="stripe"} 2.0' in text  # open
    assert 'conduit_breaker_state{provider="mock"} 0.0' in text
    assert delta("conduit_breaker_trips_total", provider="stripe") == 1


async def test_the_outbox_backlog_gauge_matches_the_table(make_client, count_rows):
    client = await make_client(trio())  # the publisher is off, so messages wait
    for _ in range(3):
        await pay(client)
    total = await count_rows(OutboxEvent)
    assert total >= 3
    assert f"conduit_outbox_pending {float(total)}" in (await client.get("/metrics")).text
    await client.app.state.outbox_publisher.publish_pending(limit=2)  # two leave the table's queue
    assert f"conduit_outbox_pending {float(total - 2)}" in (await client.get("/metrics")).text


async def test_no_payment_id_or_amount_ever_appears_in_metrics(make_client):
    client = await make_client(trio())
    body = (await pay(client, amount=123457)).json()
    text = (await client.get("/metrics")).text
    assert body["id"] not in text and "123457" not in text


async def test_the_provider_call_is_a_span_with_the_provider_name(make_client, monkeypatch):
    exporter = InMemorySpanExporter()
    local = TracerProvider()
    local.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("conduit.services.payments.tracer", local.get_tracer("test"))
    client = await make_client(trio(stripe=["down"]))
    pid = (await pay(client)).json()["id"]
    spans = [s for s in exporter.get_finished_spans() if s.name == "provider.authorize"]
    assert [(s.attributes["conduit.provider"], s.attributes["conduit.ok"]) for s in spans] == [
        ("stripe", False),
        ("mock", True),
    ]
    assert all(s.attributes["conduit.payment_id"] == pid for s in spans)
    assert spans[0].attributes["conduit.error_code"] == "provider_down"


async def test_a_timeout_retry_is_recorded_on_the_span(make_client, monkeypatch):
    exporter = InMemorySpanExporter()
    local = TracerProvider()
    local.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr("conduit.services.payments.tracer", local.get_tracer("test"))
    client = await make_client(
        {"stripe": Scripted("stripe", ["timeout"]), "mock": Scripted("mock")}
    )
    await pay(client)
    (first, *_) = [s for s in exporter.get_finished_spans() if s.name == "provider.authorize"]
    assert [e.name for e in first.events] == ["retry_same_key"]


def test_tracing_is_off_unless_an_endpoint_is_set():
    assert setup_tracing(None, None, "") is None

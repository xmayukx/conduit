# Observability

`docker compose up --build` starts three extra containers next to Conduit. Their ports are
bound to this computer only.

| What | Where | For |
| --- | --- | --- |
| Grafana | http://localhost:3001 | The "Conduit overview" dashboard opens first. No login needed to look. |
| Prometheus | http://localhost:9090 | Stores the numbers. Try the query `conduit_provider_calls_total`. |
| Jaeger | http://localhost:16686 | One trace per request: HTTP, SQL, Redis, and the provider call. Pick service `conduit-api`. |

## What it looks like

![Grafana during a provider failure](../docs/images/grafana-failover.png)

The "Conduit overview" dashboard during a test in which the mock provider was switched off for about 70 seconds. The breaker opens, Stripe and Razorpay take over, and payments keep succeeding. The main README explains each panel and shows the Prometheus table and a Jaeger trace of a payment that failed over: see [Observability](../README.md#observability).

## Where the numbers come from

The API serves them at `GET /metrics` (Prometheus text). Prometheus asks every 5 seconds.
They are counts and timings only: no payment ids, amounts or keys, and labels are a short
fixed list (provider, outcome, route template, status class), so the series count stays small.
`/metrics` has no login. Keep it on a private network.

| Metric | Meaning |
| --- | --- |
| `conduit_http_requests_total`, `conduit_http_request_duration_seconds` | Requests by route template and status class. Health checks and `/metrics` are left out. |
| `conduit_provider_calls_total{outcome}` | `ok`, `declined` (a normal "no") or `unavailable` (the provider is in trouble). |
| `conduit_provider_call_duration_seconds` | Time of each provider authorize call. |
| `conduit_payment_status_changes_total{status}` | Payments moving to a status. |
| `conduit_failovers_total{from_provider,to_provider}` | Payments that worked only because another provider took over. |
| `conduit_breaker_state{provider}` / `conduit_breaker_trips_total` | 0 closed, 1 half-open, 2 open / how often it opened. |
| `conduit_webhook_events_total{outcome}` | `processed`, `ignored`, `retry`, `dead`. |
| `conduit_outbox_pending`, `conduit_dead_letter_events`, `conduit_reconciliation_open_findings` | Things waiting for attention. Read on each scrape. |

Counters count what was attempted. A request that is rolled back after counting is still
counted, so treat them as "what the app did", not as "what is saved".

## Traces

Traces are sent only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set (Compose sets it to Jaeger).
Without it nothing is exported. SQL is recorded as the statement text with placeholders, not the
values.

## Changing the dashboard

The dashboard is `grafana/dashboards/conduit.json`, loaded from disk and read-only in the UI.
Edit the JSON (or build a panel in Grafana, export it, and paste it in) and restart Grafana.

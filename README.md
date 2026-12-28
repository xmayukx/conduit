# Conduit

Payment orchestration engine: one API in front of several payment providers, with failover and a ledger that always balances. Test mode only.

**What it does**

- Takes a payment once, even if the shop sends the request ten times (idempotency keys).
- Sends it to Stripe, Razorpay or a mock provider, chosen by currency and by how healthy each provider has been in the last minute.
- If a provider fails or is too slow, a circuit breaker stops using it and the next provider takes over.
- Writes every money movement as balanced double-entry lines, so debits always equal credits.
- Reconciles every night: it compares each provider's own report with our books and raises a finding for a person to review. It never fixes anything on its own.
- Shows what is happening in a dashboard, Grafana charts, and request traces.

**Stack:** Python 3.12, FastAPI, PostgreSQL, Redis, Next.js, Prometheus, Grafana, OpenTelemetry and Jaeger, k6 and Toxiproxy for load and fault tests. Over 400 automated tests run in CI.

![Overview: a shop calls Conduit, which has six parts and talks to Stripe, Razorpay and a mock provider](docs/images/overview.png)

*Your shop talks to Conduit. Conduit talks to the providers and keeps its own record of every payment. The dashed line is the mock provider, used for tests and as the last fallback.*

## What it looks like

All screenshots are from a local run in test mode. The data comes from the demo traffic described under [Observability](#observability).

### Dashboard

![Payments overview in the dashboard](docs/images/dashboard-overview.png)

The overview page. Totals are shown per currency and are never added across currencies. It also shows how many payments were saved by failover, the number of open reconciliation findings, each provider's circuit state with its recent success rate and latency, and a filterable list of payments. The large totals come from many mock payments created during testing.

![One payment: details, timeline and ledger](docs/images/dashboard-payment-detail.png)

One payment (`USD 347.00`, captured through Stripe in test mode). The timeline shows each status change, and the ledger shows the money lines: the provider clearing account is debited the full amount, the merchant balance is credited the amount minus the fee, and the fee goes to a provider fees account. Debits equal credits. The refund button is on the same page.

![Reconciliation page](docs/images/dashboard-reconciliation.png)

The nightly reconciliation. For each provider it shows how many provider records and Conduit payments were compared, and whether the check was clean. Findings are grouped into eight kinds, such as "money at provider, no payment here" or "amount differs". Nothing is fixed automatically; each finding waits for a person to mark it reviewed.

## Run it

```bash
docker compose up --build        # API :8000, dashboard :3000, Postgres :5433, Redis :6379
curl -X POST localhost:8000/payments \
  -H 'Idempotency-Key: order-1' -H 'content-type: application/json' \
  -d '{"amount": 12999, "currency": "usd"}'
```

Amounts are integer minor units (cents, paise). Supported currencies are `INR` and `USD`; anything else gets a 422. There is no currency conversion: every payment stays in its own currency. Repeat the same call and you get the saved response with `Idempotent-Replayed: true`.

## API keys

Set `API_KEYS` to give each caller its own key: `guard:write:<key>,dashboard:read:<key>`. A `write` key can do everything; a `read` key can only look, except that the admin actions are governed by `ADMIN_TOKEN`: any valid key plus that token may use them. Send it as `Authorization: Bearer <key>`. Idempotency keys are kept separate per caller. Webhooks, health checks and `/metrics` need no key, and the interactive `/docs` are switched off.

Stop callers from retrying before you turn keys on or off, or rename a caller: a request repeated across that change is treated as a new one and can create a second payment. For `scripts/seed.py`, set `CONDUIT_API_KEY` to a write key.

**With `API_KEYS` empty, anyone who can reach the API can move money.** That is only for a local demo.

## Endpoints

- `POST /payments` (requires `Idempotency-Key`), `GET /payments/{id}` (with timeline)
- `POST /payments/{id}/capture | cancel | refund` (`Idempotency-Key` optional)
- `POST /webhooks/stripe`, `POST /webhooks/razorpay` (signed by the provider)
- `GET /payments/{id}/ledger` (money lines per transaction, and totals per account)
- `GET /providers/health` (success rate and circuit-breaker state per provider)
- `GET /payments` (newest first; filters `status`, `provider`, `currency`, `q` for an id; `limit` up to 100 and `offset`)
- `GET /summary?hours=24` (per currency: volume, refunds, net, success rate; plus failovers and open findings)
- `GET /reconciliation/summary | findings | runs` (read), and with the admin token `POST /reconciliation/findings/{id}/review` and `POST /reconciliation/runs`
- `GET /healthz`, `GET /readyz`

`POST /payments` accepts an optional `"provider": "mock" | "stripe" | "razorpay"`. It defaults to `DEFAULT_PROVIDER`.

## Providers and webhooks

Copy `.env.example` to `.env` and fill in sandbox keys. A provider is only enabled when its keys are set, and the adapters refuse anything that is not a test key (`sk_test_`, `rzp_test_`).

- **Stripe** holds the money on create (PaymentIntent with manual capture, Stripe's `pm_card_visa` test method) and takes it on capture.
- **Razorpay** creates an Order on create, so the payment stays `created` until the customer pays in Razorpay's checkout and the `payment.authorized` and `payment.captured` webhooks arrive. Razorpay cannot cancel an authorized payment, so cancel returns 502 for it.

### Stripe setup (sandbox)

1. Put the sandbox secret key (`sk_test_...`, Dashboard > Developers > API keys) in `STRIPE_SECRET_KEY`.
2. `stripe login` (then `stripe login --complete-device` after approving in the browser).
3. Forward events. Recent CLI versions require the event list:
   ```bash
   stripe listen --events payment_intent.amount_capturable_updated,payment_intent.succeeded,payment_intent.canceled,payment_intent.payment_failed,charge.refunded \
     --forward-to localhost:8000/webhooks/stripe
   ```
   Put the `whsec_...` it prints in `STRIPE_WEBHOOK_SECRET`. It belongs to the account the CLI is signed in to; after `stripe switch` it changes.
4. **Use a sandbox whose country is not India.** Indian accounts must use 3D Secure on card payments even in test mode, so a server-side confirm stops at `requires_action` and Stripe never sends `payment_intent.succeeded`. Conduit fails that payment and cancels the open PaymentIntent.

### Razorpay setup (test mode)

1. Generate a test key (Account & Settings > API Keys). Put the key id and secret in `RAZORPAY_KEY_ID` and `RAZORPAY_KEY_SECRET`. For test keys you can skip the server IP allow-list.
2. Choose a webhook secret yourself and put it in `RAZORPAY_WEBHOOK_SECRET`.
3. Razorpay cannot reach localhost. Run `ngrok http 8000`, then in the dashboard add a webhook for `https://<tunnel>/webhooks/razorpay` with the same secret and the events `payment.authorized`, `payment.captured`, `payment.failed`, `refund.processed`. The free tunnel URL changes on every restart.
4. Create payments in **INR**. To pay, open Razorpay Checkout for the Order. Indian accounts reject international test cards ("international cards are not allowed"); use UPI `success@razorpay` or a domestic test card from Razorpay's docs.
5. One Order can have several attempts. A `payment.failed` is recorded on the timeline but does not fail the payment, so the customer can try again. A payment that is never paid stays `created` for now (an expiry sweep is planned with reconciliation).

### Gotchas

- `docker compose` reads `.env` when a container is created. After changing it, run `docker compose up -d --force-recreate api`; a plain restart keeps the old values.
- `Settings()` reads `.env`, so tests that need an unset secret must pass it explicitly.
- Checked live in sandboxes: Stripe (authorize, capture, partial and full refund, cancel, webhooks, 100 parallel replays stored once, bad signature 400, dead letter) and Razorpay (order, pay, authorized and captured webhooks, partial and full refund, refund webhooks, 100 replays stored once, bad signature 400).

How a webhook is handled:

1. The signature is checked on the raw body. A bad signature gets 400 and nothing is stored.
2. The event is saved once, keyed by provider and the provider's event id. A repeat gets 200 `duplicate` and nothing else happens.
3. A background worker applies stored events. An event that asks for a state the payment is already in changes nothing, and one that arrives out of order is marked `ignored`.
4. A failure (for example the event arrives before our own request has committed the payment) is retried after 2s, 4s, 8s and so on, up to 5 minutes. After `WEBHOOK_MAX_ATTEMPTS` failures it moves to `dead_letter_events` for a person to look at.

## Routing and failover

![The circuit breaker: closed, open and half-open](docs/images/circuit-breaker.png)

`POST /payments` without a `provider` chooses one for you. Naming a provider pins the payment to it: no routing, no failover, and a 422 if it cannot take that currency.

1. **Rules.** Each provider declares the currencies it has been tried with (Stripe `USD` and `INR`, Razorpay `INR`, mock both). Per currency, `ROUTING_RULES` gives the preferred order; the defaults are INR: razorpay, stripe, mock and USD: stripe, mock. Providers without keys, or that cannot take the currency, drop out. Override one currency with JSON, e.g. `ROUTING_RULES='{"USD": ["mock", "stripe"]}'`.
2. **Health.** Redis keeps a rolling 60-second record of each provider's calls. A provider counts as failing only when it is in trouble (timeout, 5xx, 429, down); a card the bank refuses is a normal answer. Once a provider has at least `BREAKER_MIN_CALLS` recent calls, a clearly worse success rate moves it down the list (rates are rounded to tenths, so small differences keep the rule order).
3. **Circuit breaker** per provider, also in Redis. It opens when at least `BREAKER_MIN_CALLS` recent calls failed at `BREAKER_FAILURE_RATIO` or more, and then no calls go to that provider for `BREAKER_COOLDOWN_SECONDS`. After the cooldown it is half-open: exactly one real payment is let through as the test call, and that provider goes first for it. If it succeeds the breaker closes; if it fails the cooldown restarts and the payment falls back to the next provider.
   **Slow is treated as failing.** A provider call gives up after `PROVIDER_TIMEOUT_SECONDS` (3 by default, per network step), and a call that works but takes longer than `PROVIDER_SLOW_SECONDS` (1 by default, 0 turns it off) counts against that provider's health. This matters because each call holds one of the few database connections while it waits; without these limits one slow provider could stall the whole API (found by the chaos benchmark in `bench/`).
4. **Failover** happens only when creating a payment, up to `FAILOVER_MAX_ATTEMPTS` providers. A temporary failure moves on to the next provider and leaves a note on the payment's timeline. A real decline stops: another provider would not change the answer. If every provider is shut off by its breaker, the API returns 503 and saves nothing, so the same `Idempotency-Key` can be retried. If they were all tried and failed, the payment is saved as `failed` and the timeline lists who was tried.

Capture, cancel and refund never fail over, because the money is already at one provider. They go to the provider that authorized the payment. A capture that does not clearly succeed is checked against the provider: if the money was taken the payment becomes `captured`, if the hold is gone it becomes `failed`, and otherwise the API answers 502 and it stays `authorized`, so you can retry or cancel.

**Timeouts.** A timeout or 5xx may have gone through on the provider's side. Conduit first asks the same provider again with the same idempotency key, which makes it answer with what really happened, and only then moves on. One risk remains: if the first request did go through and the provider then stayed unreachable, the payment could be authorized (held, not charged) at both. Reconciliation is meant to find such orphan holds.

Redis trouble never stops payments: if the health store is unreachable, Conduit follows the rule order and records nothing.

`GET /providers/health` shows each provider's circuit, recent calls, success rate and latency. For demos, `POST /admin/providers/mock` with `{"down": true}` (also `failure_rate` and `latency_ms`) breaks or heals the mock provider while it runs. It exists only when `ADMIN_ENABLED=true` and an `ADMIN_TOKEN` is set (sent as `X-Admin-Token`); otherwise it answers 404. Never enable it on a public server.

Tests never read `.env`: with routing, a test that did could send payments to the real sandbox.

## Ledger and outbox

Every capture and refund is written to a double-entry ledger in the same database transaction as the status change. Authorize, cancel and failed payments write nothing, because no money moved.

![A $347.00 capture: one debit equals two credits](docs/images/ledger.png)

A capture of 12999 with the default 2% fee (`FEE_BASIS_POINTS=200`, rounded down; an illustrative number, not read from the providers):

| Account | Debit | Credit |
|---|---|---|
| `provider_clearing` | 12999 | |
| `merchant_balance` | | 12740 |
| `provider_fees` | | 259 |

A refund of X debits `merchant_balance` and credits `provider_clearing` by X. The fee is not returned, as with Stripe.

- Amounts are integer minor units. Each transaction balances inside one currency; there is no conversion, and totals are never added across currencies.
- Rows are never updated or deleted. A mistake is fixed with a new transaction. On Postgres, triggers (migration `0003`) make the database refuse any UPDATE or DELETE on the ledger tables.
- A transaction is unique by (payment, kind, seq). A capture is always `seq` 0 and a refund uses the amount refunded before it, so a replayed webhook or a retry cannot post the same movement twice.
- The ledger hooks into `PaymentService.transition()`, the single place a status changes. API calls and webhooks both go through it, so neither can skip it.

The outbox saves one message per status change (`payment.authorized`, `payment.captured`, `payment.partially_refunded`, `payment.refunded`, `payment.failed`, `payment.canceled`) in the same transaction. A background publisher copies unsent rows to the Redis stream `conduit.events`, oldest first, using `FOR UPDATE SKIP LOCKED`. Delivery is at-least-once: if the process dies after sending but before marking a row, it is sent again. Each stream entry carries the outbox `id`, so a reader can ignore repeats. If Redis is down, messages wait in the table and go out in order when it returns. Nothing reads the stream yet.

Tests (`tests/test_ledger_*.py`): Hypothesis checks the posting rules with random amounts and fee rates, and a stateful test runs random histories (create, capture, cancel, refund, provider failures, replayed and out-of-order webhooks) and checks after every step that debits equal credits per currency, each payment's ledger matches its state, and the outbox has one message per change. Set `LEDGER_EXAMPLES` for more runs. The Postgres run (see Develop) also checks the append-only triggers.

## Reconciliation

![Three safety nets: outbox, webhooks and reconciliation](docs/images/safety-nets.png)

Once a day (and on start) a job asks each provider for its own list of payments and compares it with our payments and ledger. Run it by hand with `make reconcile`, or `python -m conduit.reconcile --provider stripe --hours 48`. Docker Compose runs it as the `reconciler` service.

It writes findings, never fixes. There are eight kinds: money at the provider with no payment here, a payment here the provider has no record of, amount, currency, status or refund differences, the same money held twice, and a payment whose ledger disagrees with its status. A finding stays `open` until a person marks it `reviewed`, and turns `resolved` by itself when a later run no longer sees the problem.

- Payments newer than `RECON_SETTLE_SECONDS` are skipped, because a webhook may still be on its way.
- If a provider's report cannot be read in full, the run is recorded as failed and changes no findings. A partial list would look like a lot of missing payments.
- Each provider has its own lock, so two copies of the job cannot step on each other.
- The mock provider keeps its own books in Redis, so it can be checked the same way.
- Amounts in findings are written in major units (`10.00 USD`).

## Expiry

A Razorpay payment starts as an order. If nobody pays it, it would sit at `created` forever. Every `EXPIRY_POLL_SECONDS` the API looks for orders older than `PAYMENT_EXPIRY_MINUTES` and asks Razorpay what is on them. Only when Razorpay says nothing was paid does the payment become `canceled`. If it was paid (a webhook got lost), the payment is left alone and gets a note on its timeline for a person to look at. If Razorpay cannot be reached, nothing changes.

## Dashboard

`dashboard/` is a Next.js app (see `dashboard/README.md`). It shows payments, provider health, a payment's timeline and ledger, and reconciliation findings, and has buttons to capture, cancel and refund. Pages are rendered on the server and call the API from there, so the admin token is never sent to the browser.

- **It has no login.** Keep it on a private network. Anyone who can open it can use its buttons.
- "Mark reviewed" and "Check now" appear only when `ADMIN_TOKEN` is set. Set the same value on the API with `ADMIN_ENABLED=true`. The mock-provider switch uses this same token.
- `make seed` adds ten sample mock payments (USD and INR, some refunded or canceled) to a running API.
- Totals are shown per currency and never added together.

## Observability

`docker compose up --build` also starts Prometheus, Grafana and Jaeger. Ports are bound to this computer only. Details and the list of metrics are in [observability/README.md](observability/README.md).

| What | Where | For |
| --- | --- | --- |
| Grafana | http://localhost:3001 | The "Conduit overview" dashboard. No login needed to look. |
| Prometheus | http://localhost:9090 | Stores the numbers the API serves at `/metrics`. |
| Jaeger | http://localhost:16686 | One trace per request: HTTP, SQL, Redis and the provider call. Pick service `conduit-api`. |

### A failover, seen in Grafana

![Grafana dashboard during a provider failure](docs/images/grafana-failover.png)

This is a 3-minute test with a steady 2 payments a second, with the mock provider first in the routing order. For about 70 seconds in the middle the mock provider was switched off.

- **Provider calls per second:** the red line (`mock unavailable`) rises as the mock starts failing. After a few failed calls the breaker opens, so the mock stops getting traffic. The Razorpay and Stripe lines rise as they take over.
- **Failovers and breaker trips:** the green line is payments that worked only because another provider took over. The yellow line is the breaker opening for the mock.
- **Payments by new status:** payments kept being authorized and captured the whole time. All 379 payments in the test succeeded.
- **Circuit breaker:** all three are `closed` again at the end, because the mock came back and passed its test call.
- **Latency:** while Stripe and Razorpay were serving, create-payment latency rose to between 1 and 2.5 seconds. In the "Provider latency p95" panel, Stripe's test API is the slow one (about 2 seconds), Razorpay is far quicker (roughly 0.1 to 0.2 seconds) and the mock answers in about a millisecond. Latency dropped again when traffic returned to the mock.

### The numbers, in Prometheus

![Prometheus table of provider calls](docs/images/prometheus-provider-calls.png)

The query `sum by (provider, outcome) (conduit_provider_calls_total)` counts provider calls by result. `unavailable` means the provider was in trouble. `declined` is a normal "no" from the provider (for example a declined card), not a sign of trouble. Counters start again from zero when the API restarts.

### One request, step by step

![A Jaeger trace of one create-payment request that failed over](docs/images/jaeger-failover-trace.png)

A single `POST /payments` that took 91 ms, with 33 spans: database queries, Redis calls and the provider calls. There are two `provider.authorize` spans. The first, on the mock provider, ended after 0.07 ms with the error `provider_down`. The second, on Razorpay, took 68 ms and succeeded. Each span carries the provider name and the payment id, so you can see exactly which provider handled which attempt.

### Try a failover yourself

The mock provider has a demo switch. It is off by default and needs an admin token. By default real providers come first in the routing order and the mock is last, so reorder the rules to see the mock fail over to a real provider. Put these in `.env`:

```bash
ADMIN_ENABLED=true
ADMIN_TOKEN=pick-a-long-random-value
ROUTING_RULES={"USD":["mock","stripe"],"INR":["mock","razorpay","stripe"]}
```

Restart the API, send payments, then switch the mock off and on again:

```bash
curl -X POST localhost:8000/admin/providers/mock \
  -H "X-Admin-Token: $ADMIN_TOKEN" -H 'content-type: application/json' -d '{"down": true}'
# watch Grafana, then:
curl -X POST localhost:8000/admin/providers/mock \
  -H "X-Admin-Token: $ADMIN_TOKEN" -H 'content-type: application/json' -d '{"down": false}'
```

`{"failure_rate": 0.3}` makes it flaky instead of down, and `{"latency_ms": 2000}` makes it slow.

## Benchmarks

A separate rig in [bench/](bench/README.md) (its own database, a fake Stripe that answers in 25 ms, Toxiproxy to break the link, and k6 for load) measures capacity, correctness and fault handling. Full tables are in [bench/RESULTS.md](bench/RESULTS.md).

**Everything runs on one laptop (Apple M3), against a pretend provider.** The numbers describe Conduit on that setup. They say nothing about real Stripe or Razorpay, or about any other machine.

![The benchmark rig, the capacity chart and the fault results](docs/images/benchmarks.png)

| Question | Result |
| --- | --- |
| How many payments per second? | One API worker keeps up to 200 a second (p95 37 ms). Four workers keep up to 300 a second (p95 87 ms) and finish 485 a second when asked for 600. Past the limit, answers stay correct but queue up. |
| Is the money right under load? | 50 full payment lives a second for a minute (create, capture, partial refund, read): 12,004 requests, none wrong. Ledger debits equal credits everywhere, and the provider's own counts equal Conduit's. |
| Does a repeated request ever charge twice? | 300 idempotency keys, each sent 10 times at once: 300 payments, 0 duplicates. |
| What if the provider breaks? | Refused or cut connections: 100% of payments succeeded and the provider was dropped within seconds. A provider that is slow or never answers was a real problem; see below. |

### What the fault tests found, and what changed

The first run of the fault tests found a real flaw. Conduit holds a database connection while it waits for the provider, and the pool has only 15. When a provider was slow or silent, all 15 connections were stuck waiting, and even plain reads queued for up to 30 seconds. A merely slow provider also never counted as failing, so it was never switched off.

![The 15-connection pool, and the results before and after the first fix](docs/images/the-bug.png)

The first fix is in place: a 3-second deadline on every provider call (`PROVIDER_TIMEOUT_SECONDS`), and a call slower than 1 second counts as a bad call (`PROVIDER_SLOW_SECONDS`), so the router moves to the next provider.

| Stripe is... | Succeeded, before → after | Typical wait, before → after | Slowest 5%, before → after |
| --- | --- | --- | --- |
| 1.5 s slower | 100% → 100% | 16.7 s → 12 ms | 29.7 s → 12.1 s |
| silent (never answers) | 20.5% → 93.4% | 33.8 s → 11.4 s | 39.5 s → 31.6 s |

This is better, not finished. In the never-answers case about 7% of payments still failed, and the provider was not used again in the 45 seconds after it recovered (most likely because the one-minute health window still remembered the bad calls; not confirmed). Provider calls now run with no database transaction open (see [Design notes](#design-notes)). The fault tests have not been run again since, so the figures below are from before that change.

Two more honest notes from the benchmark work: an early "4 workers" run was really 1 worker, because the test harness restarted the API container with default settings. The rig now counts worker processes and checks the container was never restarted. And when a call fails after the provider has already done the work (a cut connection), the provider can hold a payment Conduit has no record of. Reconciliation exists to catch exactly that.

## Develop

```bash
uv sync
uv run pytest -q                 # SQLite + fake Redis, no services needed
docker compose exec db createdb -U conduit conduit_test   # once; the fixtures drop tables, so never point tests at your dev database
TEST_DATABASE_URL=postgresql+asyncpg://conduit:conduit@localhost:5433/conduit_test uv run pytest -q
uv run ruff check . && uv run alembic check
cd dashboard && npm ci && npm run lint && npm run typecheck && npm test && npm run build
```

## Design notes

![The payment states, and the one move that is rejected](docs/images/payment-life.png)

![Ten identical requests become one payment](docs/images/idempotency.png)

- `state_machine.py` is the only place that decides legal status changes. A refund before capture is rejected before any provider call.
- Idempotency has two layers: a Redis lock stops concurrent duplicates; a unique DB row written in the same transaction as the payment is the real guarantee. Business errors are not saved, so a retry with the same key can succeed.
- Every provider call carries its own idempotency key, so a repeated call is not performed twice by the provider.
- Provider calls run with no database transaction open, so a slow provider holds no connection or row lock. The payment is marked `in_flight` meanwhile: another operation on it gets 409, and its webhooks wait. If a process dies mid-call the provider may be ahead of us. Repeating a create with the same `Idempotency-Key` carries on with the same payment and provider key; until then the payment stays `created` and cannot be canceled. After a refund with no confirmed outcome, the next refund request first asks the provider how much it has given back and brings the books up to date; repeating the lost request does not refund twice. A repeat is recognised by its `Idempotency-Key`, or by the amount when it has none. Razorpay takes no key, so a repeated create there opens a second unpaid order.
- Razorpay refund webhooks are only recorded on the timeline. Refund amounts come from our own refund calls.

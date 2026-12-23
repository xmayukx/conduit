# Conduit

Payment orchestration engine: one API in front of several payment providers, with failover and a ledger that always balances. Test mode only.

## Run it

```bash
docker compose up --build        # API :8000, dashboard :3000, Postgres :5433, Redis :6379
curl -X POST localhost:8000/payments \
  -H 'Idempotency-Key: order-1' -H 'content-type: application/json' \
  -d '{"amount": 12999, "currency": "usd"}'
```

Amounts are integer minor units (cents, paise). Supported currencies are `INR` and `USD`; anything else gets a 422. There is no currency conversion: every payment stays in its own currency. Repeat the same call and you get the saved response with `Idempotent-Replayed: true`.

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

`POST /payments` without a `provider` chooses one for you. Naming a provider pins the payment to it: no routing, no failover, and a 422 if it cannot take that currency.

1. **Rules.** Each provider declares the currencies it has been tried with (Stripe `USD` and `INR`, Razorpay `INR`, mock both). Per currency, `ROUTING_RULES` gives the preferred order; the defaults are INR: razorpay, stripe, mock and USD: stripe, mock. Providers without keys, or that cannot take the currency, drop out. Override one currency with JSON, e.g. `ROUTING_RULES='{"USD": ["mock", "stripe"]}'`.
2. **Health.** Redis keeps a rolling 60-second record of each provider's calls. A provider counts as failing only when it is in trouble (timeout, 5xx, 429, down); a card the bank refuses is a normal answer. Once a provider has at least `BREAKER_MIN_CALLS` recent calls, a clearly worse success rate moves it down the list (rates are rounded to tenths, so small differences keep the rule order).
3. **Circuit breaker** per provider, also in Redis. It opens when at least `BREAKER_MIN_CALLS` recent calls failed at `BREAKER_FAILURE_RATIO` or more, and then no calls go to that provider for `BREAKER_COOLDOWN_SECONDS`. After the cooldown it is half-open: exactly one real payment is let through as the test call, and that provider goes first for it. If it succeeds the breaker closes; if it fails the cooldown restarts and the payment falls back to the next provider.
   **Slow is treated as failing.** A provider call gives up after `PROVIDER_TIMEOUT_SECONDS` (3 by default, per network step), and a call that works but takes longer than `PROVIDER_SLOW_SECONDS` (1 by default, 0 turns it off) counts against that provider's health. This matters because each call holds one of the few database connections while it waits; without these limits one slow provider could stall the whole API (found by the chaos benchmark in `bench/`).
4. **Failover** happens only when creating a payment, up to `FAILOVER_MAX_ATTEMPTS` providers. A temporary failure moves on to the next provider and leaves a note on the payment's timeline. A real decline stops: another provider would not change the answer. If every provider is shut off by its breaker, the API returns 503 and saves nothing, so the same `Idempotency-Key` can be retried. If they were all tried and failed, the payment is saved as `failed` and the timeline lists who was tried.

Capture, cancel and refund never fail over, because the money is already at one provider. They go to the provider that authorized the payment.

**Timeouts.** A timeout or 5xx may have gone through on the provider's side. Conduit first asks the same provider again with the same idempotency key, which makes it answer with what really happened, and only then moves on. One risk remains: if the first request did go through and the provider then stayed unreachable, the payment could be authorized (held, not charged) at both. Reconciliation is meant to find such orphan holds.

Redis trouble never stops payments: if the health store is unreachable, Conduit follows the rule order and records nothing.

`GET /providers/health` shows each provider's circuit, recent calls, success rate and latency. For demos, `POST /admin/providers/mock` with `{"down": true}` (also `failure_rate` and `latency_ms`) breaks or heals the mock provider while it runs. It exists only when `ADMIN_ENABLED=true` and an `ADMIN_TOKEN` is set (sent as `X-Admin-Token`); otherwise it answers 404. Never enable it on a public server.

Tests never read `.env`: with routing, a test that did could send payments to the real sandbox.

## Ledger and outbox

Every capture and refund is written to a double-entry ledger in the same database transaction as the status change. Authorize, cancel and failed payments write nothing, because no money moved.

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

- `state_machine.py` is the only place that decides legal status changes. A refund before capture is rejected before any provider call.
- Idempotency has two layers: a Redis lock stops concurrent duplicates; a unique DB row written in the same transaction as the payment is the real guarantee. Business errors are not saved, so a retry with the same key can succeed.
- Every provider call carries its own idempotency key, so a repeated call is not performed twice by the provider.
- Known limit for now: the provider call happens inside the DB transaction, so a crash after the provider accepts but before the commit can leave the provider ahead of us. The outbox above carries events out, not provider calls.
- Razorpay refund webhooks are only recorded on the timeline. Refund amounts come from our own refund calls.

# Conduit

Payment orchestration engine: one API in front of several payment providers, with failover and a ledger that always balances. Test mode only.

## Run it

```bash
docker compose up --build        # API on :8000, Postgres on :5433, Redis on :6379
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

## Develop

```bash
uv sync
uv run pytest -q                 # SQLite + fake Redis, no services needed
docker compose exec db createdb -U conduit conduit_test   # once; the fixtures drop tables, so never point tests at your dev database
TEST_DATABASE_URL=postgresql+asyncpg://conduit:conduit@localhost:5433/conduit_test uv run pytest -q
uv run ruff check . && uv run alembic check
```

## Design notes

- `state_machine.py` is the only place that decides legal status changes. A refund before capture is rejected before any provider call.
- Idempotency has two layers: a Redis lock stops concurrent duplicates; a unique DB row written in the same transaction as the payment is the real guarantee. Business errors are not saved, so a retry with the same key can succeed.
- Every provider call carries its own idempotency key, so a repeated call is not performed twice by the provider.
- Known limit for now: the provider call happens inside the DB transaction, so a crash after the provider accepts but before the commit can leave the provider ahead of us. The outbox above carries events out, not provider calls.
- Razorpay refund webhooks are only recorded on the timeline. Refund amounts come from our own refund calls.

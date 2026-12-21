# Conduit

Payment orchestration engine: one API in front of several payment providers, with failover and a ledger that always balances. Test mode only.

## Run it

```bash
docker compose up --build        # API on :8000, Postgres on :5433, Redis on :6379
curl -X POST localhost:8000/payments \
  -H 'Idempotency-Key: order-1' -H 'content-type: application/json' \
  -d '{"amount": 12999, "currency": "usd"}'
```

Amounts are integer minor units (cents). Repeat the same call and you get the saved response with `Idempotent-Replayed: true`.

## Endpoints

- `POST /payments` (requires `Idempotency-Key`), `GET /payments/{id}` (with timeline)
- `POST /payments/{id}/capture | cancel | refund` (`Idempotency-Key` optional)
- `GET /healthz`, `GET /readyz`

## Develop

```bash
uv sync
uv run pytest -q                 # SQLite + fake Redis, no services needed
TEST_DATABASE_URL=postgresql+asyncpg://conduit:conduit@localhost:5433/conduit uv run pytest -q
uv run ruff check . && uv run alembic check
```

## Design notes

- `state_machine.py` is the only place that decides legal status changes. A refund before capture is rejected before any provider call.
- Idempotency has two layers: a Redis lock stops concurrent duplicates; a unique DB row written in the same transaction as the payment is the real guarantee. Business errors are not saved, so a retry with the same key can succeed.
- Known limit for now: the provider call happens inside the DB transaction. A planned change passes the payment id to providers as their own idempotency key and moves to an outbox.

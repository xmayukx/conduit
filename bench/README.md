# Benchmarks

A load-test rig for Conduit. It runs in its own Docker Compose project (`conduit-bench`) with its
own Postgres (in memory), Redis and ports. It does **not** read the repository's `.env`, so it
cannot touch a real key or your development data.

```
k6 (load) ──> API ──> Toxiproxy ──> fake Stripe
                │        ▲
                │        └── the rig cuts, slows or breaks this link on a timer
                └──> Postgres, Redis
```

- `fake_stripe.py` answers the few Stripe calls Conduit makes, after 25 ms, and counts what it
  created, so "what the provider did" can be compared with "what Conduit recorded".
- `k6/` holds the load scripts. `run.py` starts a clean stack for each scenario, runs k6, injects
  faults through Toxiproxy, then checks the database and the fake provider.
- `RESULTS.md` is generated from `results/*.json`. Raw k6 output stays in `results/raw` (ignored).

```bash
make bench                              # everything (about 35 minutes)
uv run python bench/run.py capacity 1   # create-payment rate, one API worker  (also: 4)
uv run python bench/run.py flow         # create, capture, refund; then check the books
uv run python bench/run.py idempotency  # the same request 10 times at once
uv run python bench/run.py chaos refused   # also: reset, slow, blackhole
uv run python bench/run.py report       # rewrite RESULTS.md
```

## Reading the numbers fairly

- The load generator, API, database and fake provider share one computer, so the load generator
  takes CPU from the API. A real setup would separate them.
- The provider is fake and has no network distance. The 25 ms is a choice, not a measurement of
  Stripe.
- Every scenario starts from an empty database, and checks that the API container was not
  restarted while it ran (an early version of this rig did restart it and mislabelled a
  1-worker run as 4 workers).
- A single 30-second run is one sample. Repeats at the same load differed by up to 2x in p95.

## What the first chaos run found, and what changed

The first run showed that a slow or silent provider froze the whole API: each provider call holds
one of the 15 database connections while it waits, so slow calls used them all up. Conduit then
got a 3 second provider deadline (`PROVIDER_TIMEOUT_SECONDS`) and treated calls slower than 1 second
(`PROVIDER_SLOW_SECONDS`) as unhealthy. The old numbers are kept in `results/before-fix/`.

| 45 s fault at 50 payments/s | Succeeded | Typical wait (p50) | Slowest 5% (p95) |
| --- | --- | --- | --- |
| Provider 1.5 s slower, before | 100% | 16.7 s | 29.7 s |
| Provider 1.5 s slower, after | 100% | 12 ms | 12.1 s |
| Provider never answers, before | 20.5% | 33.8 s | 39.5 s |
| Provider never answers, after | 93.4% | 11.4 s | 31.6 s |

Refused and cut connections were re-run after the change and did not get worse. What is left: a
silent provider still costs about 6 s per payment (3 s deadline, one retry with the same key) and
about 7% of payments failed in that run. Not holding a database connection during the provider call
would remove the cause rather than shorten it. Neither provider was used again within the 45 s
after recovery, most likely because the 60 s health window still remembered the bad calls (not
confirmed).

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

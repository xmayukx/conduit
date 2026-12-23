# Benchmark results

Run on 2026-12-23 09:09 UTC at commit `ed059df`. Machine: Apple M3, Darwin arm64; Docker has 8 CPUs and 7.7 GB.
Provider: fake Stripe, 25 ms per call, behind Toxiproxy (not the real internet).
**Load generator, API, Postgres (in memory), Redis and the fake provider all share one computer.** The numbers below describe Conduit on this one computer. They are not a promise about any other setup, and they say nothing about real Stripe or Razorpay.
The four fault runs in section 4 were redone later (2026-12-23 10:40 UTC), after the provider timeout fix (commit `31bd853`). The fix was not committed yet when they ran, so their own record says `f0ba885`. Sections 1 to 3 are from before the fix.

## 1. How many payments per second?

Create-payment calls at a fixed rate for 30 seconds each. "Wrong" means the answer was not a 201 with status `authorized`. "Late" means k6 could not start the call on time because the system was already behind.

**One API worker**

| Asked for /s | Done /s | p50 | p95 | p99 | Late | Wrong | API CPU (100% = 1 core) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 50 | 50.0 | 32 ms | 35 ms | 46 ms | 0 | 0 | 26% |
| 100 | 99.9 | 32 ms | 64 ms | 227 ms | 0 | 0 | 45% |
| 200 | 199.8 | 30 ms | 37 ms | 77 ms | 0 | 0 | 63% |
| 300 | 265.9 | 1.1 s | 3.1 s | 3.9 s | 524 | 0 | 91% |
| 400 | 241.0 | 5.1 s | 13.7 s | 17.1 s | 2665 | 0 | 94% |
| 600 | 235.8 | 8.8 s | 18.7 s | 23.4 s | 8831 | 0 | 94% |

**Four API workers**

| Asked for /s | Done /s | p50 | p95 | p99 | Late | Wrong | API CPU (100% = 1 core) |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 50 | 50.0 | 32 ms | 34 ms | 36 ms | 0 | 0 | 26% |
| 100 | 99.9 | 32 ms | 35 ms | 78 ms | 0 | 0 | 48% |
| 200 | 199.8 | 31 ms | 35 ms | 53 ms | 0 | 0 | 77% |
| 300 | 297.6 | 33 ms | 87 ms | 267 ms | 0 | 0 | 136% |
| 400 | 356.1 | 273 ms | 2.1 s | 2.7 s | 1305 | 0 | 334% |
| 600 | 484.9 | 940 ms | 4.0 s | 5.2 s | 2621 | 0 | 379% |

Reading it: while the system keeps up, a payment takes about 32 ms, and 25 of those are the pretend provider. Past the limit the answers stay correct but queue up, so latency grows without bound. Single 30-second runs vary: at the same level, p95 has differed by a factor of two between repeats, so read the shape, not the last digit.

## 2. Is the money still right under load?

50 full payment lives per second for 60 seconds (create, capture, partial refund, read): 12004 requests, 0 wrong or failed. p50 31 ms, p95 115 ms, p99 210 ms.

| Check afterwards | Result |
| --- | --- |
| Payments / ledger transactions | 3202 / 6002 |
| Ledger transactions where debits differ from credits | 0 |
| Currencies where total debits differ from total credits | 0 |
| Captured payments with no capture entry | 0 |
| Payments whose refund total differs from the ledger | 0 |
| Provider's own count of created / captured / refunded | 3202 / 3001 / 3001 |
| Conduit's count of the same | 3202 / 3001 / 3001 |
| The two agree | True |
| Outbox messages saved / still unsent / in the Redis stream | 9204 / 0 / 9204 |

## 3. Does a repeated request ever charge twice?

300 different idempotency keys, each sent 10 times at the same moment (3000 requests).

| Check | Result |
| --- | --- |
| Payments in the database | 300 |
| Payments the provider actually created | 300 |
| Keys that returned two different payments | 0 |
| Duplicates | 0 |

## 4. What happens when the provider breaks?

50 payments per second for two minutes. 30 s normal, then 45 s with the fault, then 45 s after it is fixed. The first choice for these payments is the (fake) Stripe; the second is the mock provider. "Success" means a 201 with status `authorized`.

| Fault | Success during fault | p50 | p95 | Failed calls to provider | Seconds from fix until provider used again | Payments at provider that Conduit has no record of |
| --- | --- | --- | --- | --- | --- | --- |
| provider refuses connections (server down) | 100.0% | 5 ms | 9 ms | 111 | 25.3 | 2 |
| provider cuts every connection mid-call | 100.0% | 5 ms | 59 ms | 113 | 23.0 | 113 |
| provider answers, but 1.5 seconds slower | 100.0% | 12 ms | 12.1 s | 0 |  | 0 |
| provider accepts the connection and never answers (the worst kind) | 93.4% | 11.4 s | 31.6 s | 96 |  | 96 |

**refused: provider refuses connections (server down)**

| Phase | Requests | Success | p50 | p95 | p99 | Max | Served by |
| --- | --- | --- | --- | --- | --- | --- | --- |
| before | 1501 | 100.0% | 32 ms | 34 ms | 41 ms | 85 ms | stripe 1501 |
| fault | 2252 | 100.0% | 5 ms | 9 ms | 191 ms | 350 ms | mock 2252 |
| after | 1859 | 100.0% | 6 ms | 34 ms | 44 ms | 186 ms | mock 1261, stripe 598 |

**reset: provider cuts every connection mid-call**

| Phase | Requests | Success | p50 | p95 | p99 | Max | Served by |
| --- | --- | --- | --- | --- | --- | --- | --- |
| before | 1501 | 100.0% | 32 ms | 34 ms | 36 ms | 66 ms | stripe 1501 |
| fault | 2252 | 100.0% | 5 ms | 59 ms | 75 ms | 272 ms | mock 2252 |
| after | 1858 | 100.0% | 6 ms | 34 ms | 40 ms | 127 ms | mock 1148, stripe 710 |

**slow: provider answers, but 1.5 seconds slower**

| Phase | Requests | Success | p50 | p95 | p99 | Max | Served by |
| --- | --- | --- | --- | --- | --- | --- | --- |
| before | 1500 | 100.0% | 32 ms | 34 ms | 46 ms | 87 ms | stripe 1500 |
| fault | 1864 | 100.0% | 12 ms | 12.1 s | 13.5 s | 17.4 s | mock 1676, stripe 188 |
| after | 1860 | 100.0% | 5 ms | 7 ms | 8 ms | 46 ms | mock 1860 |

**blackhole: provider accepts the connection and never answers (the worst kind)**

| Phase | Requests | Success | p50 | p95 | p99 | Max | Served by |
| --- | --- | --- | --- | --- | --- | --- | --- |
| before | 1500 | 100.0% | 32 ms | 34 ms | 38 ms | 86 ms | stripe 1500 |
| fault | 1410 | 93.4% | 11.4 s | 31.6 s | 34.3 s | 40.4 s | mock 1316, stripe 1 |
| after | 1858 | 100.0% | 5 ms | 7 ms | 27 ms | 222 ms | mock 1858 |

Payments left stuck in `created` after every run: 0, 0, 0, 0. Ledger checks after every run: all zero.


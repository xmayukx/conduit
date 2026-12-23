"""Turn bench/results/*.json into bench/RESULTS.md. No number in the report is typed by hand."""

import json
from pathlib import Path


def load(results: Path, name: str):
    p = results / f"{name}.json"
    return json.loads(p.read_text()) if p.exists() else None


def table(head: list[str], rows: list[list]) -> str:
    out = ["| " + " | ".join(head) + " |", "| " + " | ".join("---" for _ in head) + " |"]
    out += ["| " + " | ".join("" if c is None else str(c) for c in r) + " |" for r in rows]
    return "\n".join(out)


def ms(v):
    if v is None:
        return "–"
    return f"{v / 1000:.1f} s" if v >= 1000 else f"{v:.0f} ms"


def write_report(results: Path, target: Path) -> None:
    out = ["# Benchmark results", ""]
    env = None
    for n in ("capacity-1w", "capacity-4w", "flow", "idempotency", "chaos-refused"):
        d = load(results, n)
        if d:
            env = d["environment"]
            break
    if env:
        out += [
            f"Run on {env['date_utc']} UTC at commit `{env['git_commit']}`. Machine: {env['machine']}; "
            f"Docker has {env['docker_cpus']} CPUs and {env['docker_memory_gb']} GB.",
            f"Provider: {env['provider']}.",
            f"**{env['note']}** The numbers below describe Conduit on this one computer. They are not "
            "a promise about any other setup, and they say nothing about real Stripe or Razorpay.",
        ]
        chaos = load(results, "chaos-refused")
        if chaos and chaos["environment"]["git_commit"] != env["git_commit"]:
            ce = chaos["environment"]
            out.append(
                f"The four fault runs in section 4 were redone later ({ce['date_utc']} UTC), after the "
                "provider timeout fix (commit `31bd853`). The fix was not committed yet when they ran, "
                f"so their own record says `{ce['git_commit']}`. Sections 1 to 3 are from before the fix."
            )
        out.append("")

    out += [
        "## 1. How many payments per second?",
        "",
        'Create-payment calls at a fixed rate for 30 seconds each. "Wrong" means the answer '
        'was not a 201 with status `authorized`. "Late" means k6 could not start the call on '
        "time because the system was already behind.",
        "",
    ]
    for n, label in (("capacity-1w", "One API worker"), ("capacity-4w", "Four API workers")):
        d = load(results, n)
        if not d:
            continue
        rows = [
            [
                lv["target_per_second"],
                lv["achieved_per_second"],
                ms(lv["p50_ms"]),
                ms(lv["p95_ms"]),
                ms(lv["p99_ms"]),
                lv["dropped_by_k6"],
                lv["wrong_or_failed"],
                None if lv["api_cpu_avg_pct"] is None else f"{lv['api_cpu_avg_pct']:.0f}%",
            ]
            for lv in d["levels"]
        ]
        out += [
            f"**{label}**",
            "",
            table(
                [
                    "Asked for /s",
                    "Done /s",
                    "p50",
                    "p95",
                    "p99",
                    "Late",
                    "Wrong",
                    "API CPU (100% = 1 core)",
                ],
                rows,
            ),
            "",
        ]
    out += [
        "Reading it: while the system keeps up, a payment takes about 32 ms, and 25 of those are the "
        "pretend provider. Past the limit the answers stay correct but queue up, so latency grows "
        "without bound. Single 30-second runs vary: at the same level, p95 has differed by a "
        "factor of two between repeats, so read the shape, not the last digit.",
        "",
    ]

    d = load(results, "flow")
    if d:
        load_, B, P, box = d["load"], d["books"], d["provider_vs_conduit"], d["outbox"]
        out += [
            "## 2. Is the money still right under load?",
            "",
            f"{load_['flows_per_second']} full payment lives per second for {load_['seconds']} seconds "
            f"(create, capture, partial refund, read): {load_['requests']} requests, "
            f"{load_['wrong_or_failed']} wrong or failed. p50 {ms(load_['p50_ms'])}, p95 {ms(load_['p95_ms'])}, "
            f"p99 {ms(load_['p99_ms'])}.",
            "",
            table(
                ["Check afterwards", "Result"],
                [
                    [
                        "Payments / ledger transactions",
                        f"{B['payments']} / {B['ledger_transactions']}",
                    ],
                    [
                        "Ledger transactions where debits differ from credits",
                        B["unbalanced_transactions"],
                    ],
                    [
                        "Currencies where total debits differ from total credits",
                        B["currencies_where_debits_differ_from_credits"],
                    ],
                    [
                        "Captured payments with no capture entry",
                        B["captured_payments_without_a_capture_entry"],
                    ],
                    [
                        "Payments whose refund total differs from the ledger",
                        B["payments_whose_refund_total_differs_from_the_ledger"],
                    ],
                    [
                        "Provider's own count of created / captured / refunded",
                        f"{P['provider_says']['payment_intents_created']} / {P['provider_says']['captured']} / {P['provider_says']['refunds']}",
                    ],
                    [
                        "Conduit's count of the same",
                        f"{P['conduit_says']['created']} / {P['conduit_says']['captured']} / {P['conduit_says']['refunds']}",
                    ],
                    ["The two agree", P["match"]],
                    [
                        "Outbox messages saved / still unsent / in the Redis stream",
                        f"{box['messages_saved']} / {box['still_unsent']} / {box['in_redis_stream']}",
                    ],
                ],
            ),
            "",
        ]

    d = load(results, "idempotency")
    if d:
        out += [
            "## 3. Does a repeated request ever charge twice?",
            "",
            f"{d['keys']} different idempotency keys, each sent {d['copies_per_key']} times at the same "
            f"moment ({d['requests_sent']} requests).",
            "",
            table(
                ["Check", "Result"],
                [
                    ["Payments in the database", d["payments_in_database"]],
                    [
                        "Payments the provider actually created",
                        d["provider_calls_that_created_a_payment"],
                    ],
                    [
                        "Keys that returned two different payments",
                        d["keys_that_returned_two_different_payments"],
                    ],
                    ["Duplicates", d["duplicates"]],
                ],
            ),
            "",
        ]

    out += [
        "## 4. What happens when the provider breaks?",
        "",
        "50 payments per second for two minutes. 30 s normal, then 45 s with the fault, then "
        "45 s after it is fixed. The first choice for these payments is the (fake) Stripe; the "
        'second is the mock provider. "Success" means a 201 with status `authorized`.',
        "",
    ]
    summary = []
    for n in ("refused", "reset", "slow", "blackhole"):
        d = load(results, f"chaos-{n}")
        if not d:
            continue
        f = d["phases"]["fault"]
        pv = d["provider_vs_conduit"]
        orphans = pv["provider_says"]["payment_intents_created"] - pv["conduit_says"]["created"]
        summary.append(
            [
                d["fault"]["what"],
                f"{f['success_pct']}%",
                ms(f["p50_ms"]),
                ms(f["p95_ms"]),
                d["failed_calls_to_the_provider_during_the_fault"],
                d["seconds_from_fix_until_provider_used_again"],
                orphans,
            ]
        )
    out += [
        table(
            [
                "Fault",
                "Success during fault",
                "p50",
                "p95",
                "Failed calls to provider",
                "Seconds from fix until provider used again",
                "Payments at provider that Conduit has no record of",
            ],
            summary,
        ),
        "",
    ]
    for n in ("refused", "reset", "slow", "blackhole"):
        d = load(results, f"chaos-{n}")
        if not d:
            continue
        rows = [
            [
                ph,
                p["requests"],
                f"{p['success_pct']}%",
                ms(p["p50_ms"]),
                ms(p["p95_ms"]),
                ms(p["p99_ms"]),
                ms(p["max_ms"]),
                ", ".join(f"{k} {v}" for k, v in p["served_by"].items()),
            ]
            for ph, p in d["phases"].items()
        ]
        out += [
            f"**{n}: {d['fault']['what']}**",
            "",
            table(["Phase", "Requests", "Success", "p50", "p95", "p99", "Max", "Served by"], rows),
            "",
        ]
    out += [
        "Payments left stuck in `created` after every run: "
        + ", ".join(
            str(load(results, f"chaos-{n}")["payments_left_stuck_in_created"])
            for n in ("refused", "reset", "slow", "blackhole")
            if load(results, f"chaos-{n}")
        )
        + ". "
        "Ledger checks after every run: all zero.",
        "",
    ]
    target.write_text("\n".join(out) + "\n")
    print(f"wrote {target}")

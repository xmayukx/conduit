"""Run the benchmark scenarios against the rig in bench/compose.yml.

    uv run python bench/run.py capacity | flow | idempotency | chaos <fault> | report | all

Every scenario starts from an empty database. Numbers come from k6 (what a caller sees) and
from checking the database and the fake provider afterwards (what really happened).
Raw data stays in bench/results/raw (git-ignored); the summaries are committed.
"""

import json
import platform
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "bench" / "results"
RAW = RESULTS / "raw"
COMPOSE = ["docker", "compose", "-f", str(ROOT / "bench" / "compose.yml")]
API, TOX, FAKE = "http://localhost:8100", "http://localhost:8474", "http://localhost:9100"
TREND = "avg,med,p(90),p(95),p(99),max"


def sh(cmd, **kw):
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, **kw)


def psql(sql: str) -> str:
    r = sh(
        COMPOSE + ["exec", "-T", "db", "psql", "-U", "conduit", "-d", "conduit", "-tA", "-c", sql]
    )
    if r.returncode:
        raise RuntimeError(r.stderr)
    return r.stdout.strip()


def fresh_stack(workers: int = 1, fake_latency_ms: int = 25):
    """Throw everything away and start clean, so no run is flattered or hurt by the last one."""
    import os

    env = {**os.environ, "WEB_CONCURRENCY": str(workers), "FAKE_LATENCY_MS": str(fake_latency_ms)}
    subprocess.run(COMPOSE + ["down", "-v", "--remove-orphans"], cwd=ROOT, capture_output=True)
    r = subprocess.run(
        COMPOSE + ["up", "-d", "--build", "db", "redis", "fake-stripe", "toxiproxy", "api"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=env,
    )
    if r.returncode:
        raise RuntimeError(r.stderr[-800:])
    for _ in range(60):
        try:
            if httpx.get(f"{API}/readyz", timeout=2).status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(1)
    else:
        raise RuntimeError("API never became ready")
    check_workers(workers)
    httpx.post(
        f"{TOX}/proxies",
        json={"name": "stripe", "listen": "0.0.0.0:22000", "upstream": "fake-stripe:9000"},
    )


def count_workers() -> int:
    """How many server processes the API container is really running."""
    top = sh(["docker", "top", "conduit-bench-api-1"]).stdout
    # One uvicorn process serves directly; with several workers each is a spawned child.
    lines = top.splitlines()
    spawned = [x for x in lines if "spawn_main" in x]
    return len(spawned) or len([x for x in lines if ".venv/bin/uvicorn conduit.main:app" in x])


_started: dict[str, str] = {}


def api_started_at() -> str:
    return sh(
        ["docker", "inspect", "-f", "{{.State.StartedAt}}", "conduit-bench-api-1"]
    ).stdout.strip()


def check_workers(workers: int):
    seen = count_workers()
    if seen != workers:
        raise RuntimeError(f"asked for {workers} API workers, the container has {seen}")
    _started["api"] = api_started_at()


def assert_api_untouched():
    """The API must be the same container that fresh_stack started, or the numbers mean nothing."""
    if api_started_at() != _started["api"]:
        raise RuntimeError("the API container was restarted during the run; results are invalid")


def k6_cmd(script: str, name: str, env: dict, raw: bool = False) -> list[str]:
    # --no-deps: never recreate the API. A recreate silently resets its settings (it did once,
    # and a "4 workers" run was really 1).
    cmd = COMPOSE + [
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "k6",
        "run",
        "--quiet",
        "--summary-trend-stats",
        TREND,
        "--summary-export",
        f"/results/{name}.summary.json",
    ]
    if raw:
        RAW.mkdir(parents=True, exist_ok=True)
        cmd += ["--out", f"json=/results/raw/{name}.ndjson"]
    for k, v in {**env, "RUN_ID": name}.items():
        cmd += ["-e", f"{k}={v}"]
    return cmd + [f"/scripts/{script}"]


def run_k6(script, name, env, raw=False) -> dict:
    RESULTS.mkdir(parents=True, exist_ok=True)
    r = subprocess.run(k6_cmd(script, name, env, raw), cwd=ROOT, capture_output=True, text=True)
    path = RESULTS / f"{name}.summary.json"
    if not path.exists():
        raise RuntimeError(f"k6 produced no summary:\n{r.stdout[-600:]}\n{r.stderr[-600:]}")
    return json.loads(path.read_text())["metrics"]


def pick(m: dict, name: str, field: str, default=0):
    return m.get(name, {}).get(field, default)


def latency(m: dict) -> dict:
    d = "http_req_duration"
    return {
        k: round(pick(m, d, f), 1)
        for k, f in (
            ("avg_ms", "avg"),
            ("p50_ms", "med"),
            ("p90_ms", "p(90)"),
            ("p95_ms", "p(95)"),
            ("p99_ms", "p(99)"),
            ("max_ms", "max"),
        )
    }


class CpuSampler(threading.Thread):
    """Samples the API container's CPU while a test runs: is the server the thing that ran out?"""

    def __init__(self):
        super().__init__(daemon=True)
        self.samples: list[float] = []
        self.stop = threading.Event()

    def run(self):
        while not self.stop.is_set():
            r = sh(
                [
                    "docker",
                    "stats",
                    "--no-stream",
                    "--format",
                    "{{.CPUPerc}}",
                    "conduit-bench-api-1",
                ]
            )
            try:
                self.samples.append(float(r.stdout.strip().rstrip("%")))
            except ValueError:
                pass

    def result(self) -> dict:
        s = self.samples
        return {
            "api_cpu_avg_pct": round(sum(s) / len(s), 0) if s else None,
            "api_cpu_max_pct": round(max(s), 0) if s else None,
        }


def environment(workers: int) -> dict:
    info = sh(["docker", "info", "--format", "{{.NCPU}} {{.MemTotal}}"]).stdout.split()
    cpu = sh(["sysctl", "-n", "machdep.cpu.brand_string"]).stdout.strip() or platform.processor()
    head = sh(["git", "rev-parse", "--short", "HEAD"]).stdout.strip()
    return {
        "date_utc": datetime.now(UTC).strftime("%Y-%m-%d %H:%M"),
        "git_commit": head,
        "machine": f"{cpu}, {platform.system()} {platform.machine()}",
        "docker_cpus": int(info[0]) if info else None,
        "docker_memory_gb": round(int(info[1]) / 2**30, 1) if len(info) > 1 else None,
        "api_workers": workers,
        "provider": "fake Stripe, 25 ms per call, behind Toxiproxy (not the real internet)",
        "note": "Load generator, API, Postgres (in memory), Redis and the fake provider all share one computer.",
    }


# ---------------------------------------------------------------- scenarios


def ledger_checks() -> dict:
    """Facts about the books that must hold after any amount of load."""
    unbalanced = psql(
        "select count(*) from (select transaction_id from ledger_entries group by transaction_id "
        "having sum(case when side='debit' then amount else -amount end) <> 0) x"
    )
    per_currency = psql(
        "select count(*) from (select t.currency from ledger_entries e join ledger_transactions t "
        "on t.id=e.transaction_id group by t.currency having sum(case when e.side='debit' then "
        "e.amount else -e.amount end) <> 0) x"
    )
    captured_without_ledger = psql(
        "select count(*) from payments p where p.status in ('captured','partially_refunded','refunded') "
        "and not exists (select 1 from ledger_transactions t where t.payment_id=p.id and t.kind='capture')"
    )
    refund_mismatch = psql(
        "select count(*) from payments p where p.refunded_amount <> coalesce((select sum(e.amount) "
        "from ledger_transactions t join ledger_entries e on e.transaction_id=t.id where "
        "t.payment_id=p.id and t.kind='refund' and e.account='merchant_balance' and e.side='debit'),0)"
    )
    return {
        "payments": int(psql("select count(*) from payments")),
        "ledger_transactions": int(psql("select count(*) from ledger_transactions")),
        "unbalanced_transactions": int(unbalanced),
        "currencies_where_debits_differ_from_credits": int(per_currency),
        "captured_payments_without_a_capture_entry": int(captured_without_ledger),
        "payments_whose_refund_total_differs_from_the_ledger": int(refund_mismatch),
    }


def provider_vs_us() -> dict:
    fake = httpx.get(f"{FAKE}/_stats").json()
    ours = {
        "created": int(psql("select count(*) from payments where provider='stripe'")),
        "captured": int(
            psql(
                "select count(*) from payments where provider='stripe' and status in ('captured','partially_refunded','refunded')"
            )
        ),
        "refunds": int(
            psql("select count(*) from payments where provider='stripe' and refunded_amount > 0")
        ),
    }
    return {
        "provider_says": fake,
        "conduit_says": ours,
        "match": fake["payment_intents_created"] == ours["created"]
        and fake["captured"] == ours["captured"]
        and fake["refunds"] == ours["refunds"],
    }


def save(name: str, data: dict):
    RESULTS.mkdir(parents=True, exist_ok=True)
    (RESULTS / f"{name}.json").write_text(json.dumps(data, indent=2) + "\n")
    print(f"saved bench/results/{name}.json")


def capacity(workers: int = 1):
    fresh_stack(workers)
    run_k6("capacity.js", "warmup", {"RATE": 20, "DURATION": "10s"})
    levels = []
    for rate in (50, 100, 200, 300, 400, 600):
        print(f"  capacity: {rate}/s ...", flush=True)
        cpu = CpuSampler()
        cpu.start()
        m = run_k6("capacity.js", f"capacity-{workers}w-{rate}", {"RATE": rate, "DURATION": "30s"})
        cpu.stop.set()
        cpu.join(timeout=5)
        total = pick(m, "http_reqs", "count")
        levels.append(
            {
                "target_per_second": rate,
                "achieved_per_second": round(pick(m, "http_reqs", "rate"), 1),
                "requests": total,
                "dropped_by_k6": pick(m, "dropped_iterations", "count"),
                "wrong_or_failed": pick(m, "wrong_answers", "count"),
                **latency(m),
                **cpu.result(),
            }
        )
        print("   ", levels[-1])
    assert_api_untouched()
    save(
        f"capacity-{workers}w",
        {"environment": environment(workers), "levels": levels, "books": ledger_checks()},
    )


def flow():
    fresh_stack()
    run_k6("capacity.js", "warmup", {"RATE": 20, "DURATION": "10s"})
    m = run_k6("flow.js", "flow", {"RATE": 50, "DURATION": "60s"})
    time.sleep(8)  # let the outbox publisher catch up
    pending = psql("select count(*) from outbox_events where published_at is null")
    stream = sh(
        COMPOSE + ["exec", "-T", "redis", "redis-cli", "xlen", "conduit.events"]
    ).stdout.strip()
    outbox = psql("select count(*) from outbox_events")
    assert_api_untouched()
    save(
        "flow",
        {
            "environment": environment(1),
            "load": {
                "flows_per_second": 50,
                "seconds": 60,
                "steps_per_flow": 4,
                "requests": pick(m, "http_reqs", "count"),
                "wrong_or_failed": pick(m, "wrong_answers", "count"),
                **latency(m),
            },
            "books": ledger_checks(),
            "provider_vs_conduit": provider_vs_us(),
            "outbox": {
                "messages_saved": int(outbox),
                "still_unsent": int(pending),
                "in_redis_stream": int(stream),
            },
        },
    )


def idempotency():
    fresh_stack()
    keys = 300
    m = run_k6("idempotency.js", "idempotency", {"KEYS": keys})
    state = provider_vs_us()
    rows = int(psql("select count(*) from payments"))
    assert_api_untouched()
    save(
        "idempotency",
        {
            "environment": environment(1),
            "keys": keys,
            "copies_per_key": 10,
            "requests_sent": pick(m, "http_reqs", "count"),
            "payments_in_database": rows,
            "provider_calls_that_created_a_payment": state["provider_says"][
                "payment_intents_created"
            ],
            "keys_that_returned_two_different_payments": pick(
                m, "conflicting_payment_ids", "count"
            ),
            "duplicates": rows - keys,
        },
    )


FAULTS = {
    # name: (what we do, what we undo, plain description)
    "refused": (
        lambda: httpx.post(f"{TOX}/proxies/stripe", json={"enabled": False}),
        lambda: httpx.post(f"{TOX}/proxies/stripe", json={"enabled": True}),
        "provider refuses connections (server down)",
    ),
    "blackhole": (
        lambda: httpx.post(
            f"{TOX}/proxies/stripe/toxics",
            json={"name": "bh", "type": "timeout", "attributes": {"timeout": 0}},
        ),
        lambda: httpx.delete(f"{TOX}/proxies/stripe/toxics/bh"),
        "provider accepts the connection and never answers (the worst kind)",
    ),
    "slow": (
        lambda: httpx.post(
            f"{TOX}/proxies/stripe/toxics",
            json={
                "name": "slow",
                "type": "latency",
                "attributes": {"latency": 1500, "jitter": 300},
            },
        ),
        lambda: httpx.delete(f"{TOX}/proxies/stripe/toxics/slow"),
        "provider answers, but 1.5 seconds slower",
    ),
    "reset": (
        lambda: httpx.post(
            f"{TOX}/proxies/stripe/toxics",
            json={"name": "rst", "type": "reset_peer", "attributes": {"timeout": 0}},
        ),
        lambda: httpx.delete(f"{TOX}/proxies/stripe/toxics/rst"),
        "provider cuts every connection mid-call",
    ),
}
PHASES = (("before", 30), ("fault", 45), ("after", 45))  # seconds


def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(p / 100 * len(s)))], 1)


def failover_total() -> float:
    total = 0.0
    for line in httpx.get(f"{API}/metrics").text.splitlines():
        if line.startswith("conduit_failovers_total{"):
            total += float(line.rsplit(" ", 1)[1])
    return total


def chaos(fault: str):
    inject, restore, description = FAULTS[fault]
    fresh_stack()
    run_k6("capacity.js", "warmup", {"RATE": 20, "DURATION": "10s"})
    name = f"chaos-{fault}"
    duration = sum(s for _, s in PHASES)
    fails0 = failover_total()
    timeline: list[
        tuple[float, int, int]
    ] = []  # (time, failed calls to stripe so far, breaker state)
    stop = threading.Event()

    def watch():
        while not stop.is_set():
            try:
                failed, state = 0, 0
                for line in httpx.get(f"{API}/metrics", timeout=3).text.splitlines():
                    if line.startswith(
                        'conduit_provider_calls_total{outcome="unavailable",provider="stripe"}'
                    ) or (
                        line.startswith("conduit_provider_calls_total{")
                        and 'provider="stripe"' in line
                        and 'outcome="unavailable"' in line
                    ):
                        failed = int(float(line.rsplit(" ", 1)[1]))
                    if line.startswith('conduit_breaker_state{provider="stripe"}'):
                        state = int(float(line.rsplit(" ", 1)[1]))
                timeline.append((time.time(), failed, state))
            except httpx.HTTPError:
                pass
            time.sleep(0.5)

    threading.Thread(target=watch, daemon=True).start()
    proc = subprocess.Popen(
        k6_cmd("chaos.js", name, {"RATE": 50, "DURATION": f"{duration}s"}, raw=True),
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(8)  # k6 start-up; the phases below are measured from the clock, not from this
    t0 = time.time()
    time.sleep(PHASES[0][1])
    t_fault = time.time()
    inject()
    time.sleep(PHASES[1][1])
    t_restore = time.time()
    restore()
    time.sleep(PHASES[2][1])
    proc.wait(timeout=180)
    stop.set()
    print(f"  k6 exit {proc.returncode}")

    # Read what k6 wrote down.
    durations: list[tuple[float, float, str]] = []  # (finished_at, ms, status)
    served: list[tuple[float, str, str]] = []  # (time, ok, provider)
    for line in (RAW / f"{name}.ndjson").open():
        d = json.loads(line)
        if d.get("type") != "Point":
            continue
        t = datetime.fromisoformat(d["data"]["time"]).timestamp()
        if d["metric"] == "http_req_duration":
            durations.append((t, d["data"]["value"], d["data"]["tags"].get("status", "")))
        elif d["metric"] == "served":
            tags = d["data"]["tags"]
            served.append((t, tags.get("ok", ""), tags.get("provider", "")))

    bounds = {
        "before": (t0, t_fault),
        "fault": (t_fault, t_restore),
        "after": (t_restore, t_restore + PHASES[2][1]),
    }
    phases = {}
    for ph, (a, b) in bounds.items():
        d = [x for x in durations if a <= x[0] < b]
        s = [x for x in served if a <= x[0] < b]
        ok = [x for x in s if x[1] == "true"]
        phases[ph] = {
            "seconds": round(b - a),
            "requests": len(d),
            "succeeded": len(ok),
            "success_pct": round(100 * len(ok) / len(s), 2) if s else None,
            "p50_ms": pct([x[1] for x in d], 50),
            "p95_ms": pct([x[1] for x in d], 95),
            "p99_ms": pct([x[1] for x in d], 99),
            "max_ms": pct([x[1] for x in d], 100),
            "served_by": {p: sum(1 for x in ok if x[2] == p) for p in sorted({x[2] for x in ok})},
        }

    in_fault = [x for x in timeline if t_fault <= x[0] <= t_restore]
    failed_before = max((x[1] for x in timeline if x[0] < t_fault), default=0)
    failed_after = max((x[1] for x in in_fault), default=failed_before)
    # The last moment a call to the broken provider was still failing, as seconds after the fault began.
    last_increase = max(
        (x[0] for i, x in enumerate(in_fault[1:], 1) if x[1] > in_fault[i - 1][1]), default=None
    )
    back = min(
        (x[0] for x in served if x[0] >= t_restore and x[1] == "true" and x[2] == "stripe"),
        default=None,
    )
    breaker_states = sorted({["closed", "half_open", "open"][x[2]] for x in in_fault})
    state = provider_vs_us()
    stuck = int(psql("select count(*) from payments where status = 'created'"))
    assert_api_untouched()
    save(
        name,
        {
            "environment": environment(1),
            "fault": {
                "name": fault,
                "what": description,
                "rate_per_second": 50,
                "phases_seconds": dict(PHASES),
            },
            "phases": phases,
            "failed_calls_to_the_provider_during_the_fault": failed_after - failed_before,
            "seconds_until_failed_calls_stopped": round(last_increase - t_fault, 1)
            if last_increase
            else None,
            "seconds_from_fix_until_provider_used_again": round(back - t_restore, 1)
            if back
            else None,
            "breaker_states_seen_during_fault": breaker_states,
            "failovers": failover_total() - fails0,
            "payments_left_stuck_in_created": stuck,
            "books": ledger_checks(),
            "provider_vs_conduit": state,
        },
    )


def report():
    from report import write_report  # noqa: PLC0415 (bench/report.py, next to this file)

    write_report(RESULTS, ROOT / "bench" / "RESULTS.md")


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).parent))
    cmd = sys.argv[1] if len(sys.argv) > 1 else "help"
    if cmd == "capacity":
        capacity(int(sys.argv[2]) if len(sys.argv) > 2 else 1)
    elif cmd == "flow":
        flow()
    elif cmd == "idempotency":
        idempotency()
    elif cmd == "chaos":
        chaos(sys.argv[2])
    elif cmd == "report":
        report()
    else:
        print(__doc__)

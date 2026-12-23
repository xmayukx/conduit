import Link from "next/link";
import { Suspense } from "react";
import { apiGet } from "@/lib/api";
import { formatMoney, formatPercent, formatTime } from "@/lib/format";
import type { PaymentPage, ProviderHealth, Summary } from "@/lib/types";
import { Panel, Pill, Problem, Skeleton, Td, Th, first, settle } from "@/components/ui";

const WINDOWS = [
  { hours: 24, label: "24 hours" },
  { hours: 168, label: "7 days" },
  { hours: 720, label: "30 days" },
];
const STATUSES = ["created", "authorized", "captured", "partially_refunded", "refunded", "failed", "canceled"];
const PROVIDERS = ["mock", "stripe", "razorpay"];
const PAGE_SIZE = 25;

export default function Overview(props: PageProps<"/">) {
  return (
    <div className="space-y-6">
      <h1 className="text-2xl font-extrabold tracking-tight">Payments</h1>
      <Suspense fallback={<Skeleton height="h-48" />}>
        <SummarySection searchParams={props.searchParams} />
      </Suspense>
      <Suspense fallback={<Skeleton />}>
        <ProviderSection />
      </Suspense>
      <Suspense fallback={<Skeleton height="h-96" />}>
        <PaymentsSection searchParams={props.searchParams} />
      </Suspense>
    </div>
  );
}

type Search = PageProps<"/">["searchParams"];

async function SummarySection({ searchParams }: { searchParams: Search }) {
  const sp = await searchParams;
  const hours = WINDOWS.find((w) => String(w.hours) === first(sp.hours))?.hours ?? 24;
  const result = await settle(apiGet<Summary>("/summary", { hours }));
  if ("error" in result) return <Problem error={result.error} />;
  const s = result.data;
  return (
    <section aria-labelledby="summary-title" className="space-y-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h2 id="summary-title" className="text-sm font-semibold text-zinc-700">
          Last {WINDOWS.find((w) => w.hours === hours)?.label}
        </h2>
        <nav aria-label="Time window" className="flex gap-1">
          {WINDOWS.map((w) => (
            <Link
              key={w.hours}
              href={`/?hours=${w.hours}`}
              aria-current={w.hours === hours ? "page" : undefined}
              className={`rounded-full px-3 py-1 text-xs font-semibold ${w.hours === hours ? "bg-zinc-900 text-white" : "bg-white text-zinc-700 ring-1 ring-zinc-200 hover:bg-zinc-50"}`}
            >
              {w.label}
            </Link>
          ))}
        </nav>
      </div>

      {s.currencies.length === 0 ? (
        <Panel>
          <p className="text-sm text-zinc-600">No payments in this window yet.</p>
        </Panel>
      ) : (
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-3">
          {s.currencies.map((c) => (
            <Panel key={c.currency} title={`${c.currency} payments`}>
              <p className="text-3xl font-extrabold tabular-nums">{formatMoney(c.net, c.currency)}</p>
              <p className="text-xs text-zinc-500">net of refunds</p>
              <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-1 text-sm">
                <dt className="text-zinc-500">Captured</dt>
                <dd className="text-right tabular-nums">{formatMoney(c.volume, c.currency)}</dd>
                <dt className="text-zinc-500">Refunded</dt>
                <dd className="text-right tabular-nums">{formatMoney(c.refunded, c.currency)}</dd>
                <dt className="text-zinc-500">Success rate</dt>
                <dd className="text-right tabular-nums">{formatPercent(c.success_rate)}</dd>
                <dt className="text-zinc-500">Payments</dt>
                <dd className="text-right tabular-nums">
                  {c.payments} ({c.failed} failed)
                </dd>
              </dl>
            </Panel>
          ))}
        </div>
      )}
      <p className="text-xs text-zinc-500">Each currency is shown on its own and never added to another.</p>

      <div className="grid gap-3 sm:grid-cols-2">
        <Panel title="Saved by failover">
          <p className="text-2xl font-extrabold tabular-nums">{s.failovers}</p>
          <p className="text-xs text-zinc-500">payments another provider took over</p>
        </Panel>
        <Panel title="Reconciliation">
          <p className="text-2xl font-extrabold tabular-nums">{s.reconciliation_open}</p>
          <p className="text-xs">
            <Link href="/reconciliation" className="text-teal-800 underline">
              open findings to review
            </Link>
          </p>
        </Panel>
      </div>
    </section>
  );
}

async function ProviderSection() {
  const result = await settle(apiGet<ProviderHealth[]>("/providers/health"));
  if ("error" in result) return <Problem error={result.error} />;
  return (
    <Panel title="Provider health, recent calls">
      <div className="overflow-x-auto">
        <table className="w-full min-w-[34rem]">
          <thead>
            <tr>
              <Th>Provider</Th>
              <Th>Circuit</Th>
              <Th right>Success</Th>
              <Th right>Calls</Th>
              <Th right>Avg latency</Th>
              <Th>Takes</Th>
            </tr>
          </thead>
          <tbody className="divide-y divide-zinc-100">
            {result.data.map((p) => (
              <tr key={p.name}>
                <Td>
                  <span className="font-semibold">{p.name}</span>
                </Td>
                <Td>
                  <Pill value={p.circuit} />
                  {p.circuit === "open" && (
                    <span className="ml-2 text-xs text-zinc-500">retry in {p.retry_after_seconds}s</span>
                  )}
                </Td>
                <Td right>{p.calls ? formatPercent(p.success_rate) : "no calls"}</Td>
                <Td right>{p.calls}</Td>
                <Td right>{p.avg_latency_ms === null ? "–" : `${p.avg_latency_ms} ms`}</Td>
                <Td>{p.currencies.join(", ")}</Td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="mt-2 text-xs text-zinc-500">Window: the last {result.data[0]?.window_seconds ?? 60} seconds.</p>
    </Panel>
  );
}

async function PaymentsSection({ searchParams }: { searchParams: Search }) {
  const sp = await searchParams;
  const status = first(sp.status) ?? "";
  const provider = first(sp.provider) ?? "";
  const currency = first(sp.currency) ?? "";
  const q = first(sp.q) ?? "";
  const offset = Math.max(0, Number.parseInt(first(sp.offset) ?? "0", 10) || 0);

  const result = await settle(
    apiGet<PaymentPage>("/payments", { status, provider, currency, q, limit: PAGE_SIZE, offset }),
  );

  const link = (nextOffset: number) => {
    const params = new URLSearchParams();
    for (const [k, v] of Object.entries({ status, provider, currency, q, hours: first(sp.hours) })) {
      if (v) params.set(k, v);
    }
    if (nextOffset) params.set("offset", String(nextOffset));
    const qs = params.toString();
    return qs ? `/?${qs}` : "/";
  };

  return (
    <Panel title="Recent payments">
      <form method="get" action="/" className="mb-3 flex flex-wrap items-end gap-2 text-sm">
        {first(sp.hours) && <input type="hidden" name="hours" value={first(sp.hours)} />}
        <Select name="status" label="Status" value={status} options={STATUSES} />
        <Select name="provider" label="Provider" value={provider} options={PROVIDERS} />
        <Select name="currency" label="Currency" value={currency} options={["INR", "USD"]} />
        <label className="flex flex-col gap-1">
          <span className="text-xs text-zinc-500">Payment id</span>
          <input
            name="q"
            defaultValue={q}
            placeholder="pay_…"
            className="h-9 w-40 rounded-lg border border-zinc-300 bg-white px-2 font-mono text-xs"
          />
        </label>
        <button
          type="submit"
          className="h-9 rounded-full bg-zinc-900 px-4 text-sm font-semibold text-white hover:bg-zinc-700"
        >
          Filter
        </button>
        {(status || provider || currency || q) && (
          <Link href="/" className="h-9 self-center text-xs text-zinc-600 underline">
            clear
          </Link>
        )}
      </form>

      {"error" in result ? (
        <Problem error={result.error} />
      ) : (
        <>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[40rem]">
              <thead>
                <tr>
                  <Th>Payment</Th>
                  <Th>Provider</Th>
                  <Th>Status</Th>
                  <Th right>Amount</Th>
                  <Th right>Refunded</Th>
                  <Th>Created (UTC)</Th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-100">
                {result.data.items.map((p) => (
                  <tr key={p.id} className="hover:bg-zinc-50">
                    <Td mono>
                      <Link href={`/payments/${p.id}`} className="text-teal-800 underline">
                        {p.id}
                      </Link>
                    </Td>
                    <Td>{p.provider ?? "–"}</Td>
                    <Td>
                      <Pill value={p.status} />
                    </Td>
                    <Td right>{formatMoney(p.amount, p.currency)}</Td>
                    <Td right>{p.refunded_amount ? formatMoney(p.refunded_amount, p.currency) : "–"}</Td>
                    <Td>{formatTime(p.created_at)}</Td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {result.data.items.length === 0 && (
            <p className="py-6 text-center text-sm text-zinc-500">No payments match.</p>
          )}
          <div className="mt-3 flex items-center justify-between text-sm text-zinc-600">
            <span>
              {result.data.total === 0
                ? "0 payments"
                : `${offset + 1}–${offset + result.data.items.length} of ${result.data.total}`}
            </span>
            <span className="flex gap-3">
              {offset > 0 && (
                <Link href={link(Math.max(0, offset - PAGE_SIZE))} className="underline">
                  Newer
                </Link>
              )}
              {offset + PAGE_SIZE < result.data.total && (
                <Link href={link(offset + PAGE_SIZE)} className="underline">
                  Older
                </Link>
              )}
            </span>
          </div>
        </>
      )}
    </Panel>
  );
}

function Select({
  name,
  label,
  value,
  options,
}: {
  name: string;
  label: string;
  value: string;
  options: string[];
}) {
  return (
    <label className="flex flex-col gap-1">
      <span className="text-xs text-zinc-500">{label}</span>
      <select
        name={name}
        defaultValue={value}
        className="h-9 rounded-lg border border-zinc-300 bg-white px-2 text-sm"
      >
        <option value="">All</option>
        {options.map((o) => (
          <option key={o} value={o}>
            {o.replaceAll("_", " ")}
          </option>
        ))}
      </select>
    </label>
  );
}

import Link from "next/link";
import { Suspense } from "react";
import { ActionForm, SubmitButton } from "@/components/ActionForm";
import { Panel, Pill, Problem, Skeleton, Td, Th, first, settle } from "@/components/ui";
import { reviewFinding, runReconciliation } from "@/app/actions";
import { adminConfigured, apiGet } from "@/lib/api";
import { formatTime, kindLabel, KIND_LABEL } from "@/lib/format";
import type { FindingPage, ReconciliationSummary } from "@/lib/types";

const STATUSES = ["open", "reviewed", "resolved", "all"];
const PAGE_SIZE = 25;

export default function ReconciliationPage(props: PageProps<"/reconciliation">) {
  return (
    <div className="space-y-6">
      <h1 className="text-2xl font-extrabold tracking-tight">Reconciliation</h1>
      <p className="max-w-prose text-sm text-zinc-600">
        Each provider&apos;s own report is compared with our payments and ledger. A finding is a
        question for a person: nothing is fixed automatically.
      </p>
      <Suspense fallback={<Skeleton height="h-56" />}>
        <SummarySection />
      </Suspense>
      <Suspense fallback={<Skeleton height="h-96" />}>
        <FindingsSection searchParams={props.searchParams} />
      </Suspense>
    </div>
  );
}

async function SummarySection() {
  const result = await settle(apiGet<ReconciliationSummary>("/reconciliation/summary"));
  if ("error" in result) return <Problem error={result.error} />;
  const s = result.data;
  const admin = adminConfigured();
  return (
    <div className="grid gap-4 lg:grid-cols-2">
      <Panel title="Open findings by kind">
        <p className="mb-2 text-3xl font-extrabold tabular-nums">
          {s.open} <span className="text-sm font-normal text-zinc-500">open · {s.reviewed} reviewed</span>
        </p>
        <ul className="space-y-1 text-sm">
          {Object.keys(KIND_LABEL).map((kind) => (
            <li key={kind} className="flex justify-between gap-3">
              <span className={s.by_kind[kind] ? "" : "text-zinc-400"}>{kindLabel(kind)}</span>
              <span className={`tabular-nums ${s.by_kind[kind] ? "font-semibold" : "text-zinc-400"}`}>
                {s.by_kind[kind] ?? 0}
              </span>
            </li>
          ))}
        </ul>
      </Panel>

      <Panel
        title="Latest check of each provider"
        aside={
          admin ? (
            <ActionForm action={runReconciliation}>
              <SubmitButton tone="quiet">Check now</SubmitButton>
            </ActionForm>
          ) : undefined
        }
      >
        {s.last_runs.length === 0 ? (
          <p className="text-sm text-zinc-600">No check has run yet. It runs once a day, and on start.</p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full min-w-[26rem]">
              <thead>
                <tr>
                  <Th>Provider</Th>
                  <Th>Result</Th>
                  <Th right>Records</Th>
                  <Th right>Payments</Th>
                  <Th>Finished (UTC)</Th>
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-100">
                {s.last_runs.map((r) => (
                  <tr key={r.id}>
                    <Td>{r.provider}</Td>
                    <Td>
                      <Pill value={r.status} />
                      {r.error && <p className="mt-1 max-w-[16rem] text-xs text-rose-800">{r.error}</p>}
                    </Td>
                    <Td right>{r.records_seen}</Td>
                    <Td right>{r.payments_checked}</Td>
                    <Td>{formatTime(r.finished_at)}</Td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
        {!admin && (
          <p className="mt-3 text-xs text-zinc-500">
            &quot;Check now&quot; and &quot;Mark reviewed&quot; need ADMIN_TOKEN set on the dashboard
            and the API.
          </p>
        )}
      </Panel>
    </div>
  );
}

async function FindingsSection({ searchParams }: { searchParams: PageProps<"/reconciliation">["searchParams"] }) {
  const sp = await searchParams;
  const requested = first(sp.status);
  const status = STATUSES.includes(requested ?? "") ? (requested as string) : "open";
  const kind = first(sp.kind) ?? "";
  const offset = Math.max(0, Number.parseInt(first(sp.offset) ?? "0", 10) || 0);
  const result = await settle(
    apiGet<FindingPage>("/reconciliation/findings", { status, kind, limit: PAGE_SIZE, offset }),
  );
  const admin = adminConfigured();

  const link = (next: { status?: string; kind?: string; offset?: number }) => {
    const params = new URLSearchParams();
    const merged = { status, kind, offset, ...next };
    if (merged.status !== "open") params.set("status", merged.status);
    if (merged.kind) params.set("kind", merged.kind);
    if (merged.offset) params.set("offset", String(merged.offset));
    const qs = params.toString();
    return qs ? `/reconciliation?${qs}` : "/reconciliation";
  };

  return (
    <Panel title="Findings">
      <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
        <nav aria-label="Finding status" className="flex gap-1">
          {STATUSES.map((st) => (
            <Link
              key={st}
              href={link({ status: st, offset: 0 })}
              aria-current={st === status ? "page" : undefined}
              className={`rounded-full px-3 py-1 text-xs font-semibold ${st === status ? "bg-zinc-900 text-white" : "bg-white text-zinc-700 ring-1 ring-zinc-200 hover:bg-zinc-50"}`}
            >
              {st}
            </Link>
          ))}
        </nav>
        {kind && (
          <Link href={link({ kind: "", offset: 0 })} className="text-xs text-zinc-600 underline">
            showing only &quot;{kindLabel(kind)}&quot; · clear
          </Link>
        )}
      </div>

      {"error" in result ? (
        <Problem error={result.error} />
      ) : result.data.items.length === 0 ? (
        <p className="py-6 text-center text-sm text-zinc-500">
          {status === "open" ? "Nothing to review. The books match." : "No findings here."}
        </p>
      ) : (
        <>
          <div className="overflow-x-auto">
            <table className="w-full min-w-[46rem]">
              <thead>
                <tr>
                  <Th>What</Th>
                  <Th>Provider</Th>
                  <Th>Payment</Th>
                  <Th>We expected</Th>
                  <Th>Provider says</Th>
                  <Th>Status</Th>
                  {admin && <Th>{""}</Th>}
                </tr>
              </thead>
              <tbody className="divide-y divide-zinc-100">
                {result.data.items.map((f) => (
                  <tr key={f.id}>
                    <Td>
                      <Link href={link({ kind: f.kind, offset: 0 })} className="font-semibold hover:underline">
                        {kindLabel(f.kind)}
                      </Link>
                      <p className="max-w-[16rem] text-xs text-zinc-600">{f.detail}</p>
                    </Td>
                    <Td>{f.provider}</Td>
                    <Td mono>
                      {f.payment_id ? (
                        <Link href={`/payments/${f.payment_id}`} className="text-teal-800 underline">
                          {f.payment_id}
                        </Link>
                      ) : (
                        <span title="The provider has this; we do not">{f.reference ?? "–"}</span>
                      )}
                    </Td>
                    <Td>{f.expected}</Td>
                    <Td>{f.actual}</Td>
                    <Td>
                      <Pill value={f.status} />
                      <p className="mt-1 text-xs text-zinc-500">seen {formatTime(f.updated_at)}</p>
                    </Td>
                    {admin && (
                      <Td>
                        {f.status === "open" && (
                          <ActionForm action={reviewFinding.bind(null, f.id)}>
                            <SubmitButton tone="quiet">Mark reviewed</SubmitButton>
                          </ActionForm>
                        )}
                      </Td>
                    )}
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <div className="mt-3 flex items-center justify-between text-sm text-zinc-600">
            <span>
              {offset + 1}–{offset + result.data.items.length} of {result.data.total}
            </span>
            <span className="flex gap-3">
              {offset > 0 && (
                <Link href={link({ offset: Math.max(0, offset - PAGE_SIZE) })} className="underline">
                  Newer
                </Link>
              )}
              {offset + PAGE_SIZE < result.data.total && (
                <Link href={link({ offset: offset + PAGE_SIZE })} className="underline">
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

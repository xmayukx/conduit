import Link from "next/link";
import { Suspense } from "react";
import { ActionForm, SubmitButton } from "@/components/ActionForm";
import { Panel, Pill, Problem, Skeleton, Td, Th, first, settle } from "@/components/ui";
import { cancelPayment, capturePayment, refundPayment } from "@/app/actions";
import { apiGet, ApiError } from "@/lib/api";
import { formatDetail, formatMoney, formatTime } from "@/lib/format";
import type { Ledger, PaymentDetail } from "@/lib/types";

export default function PaymentPage(props: PageProps<"/payments/[id]">) {
  return (
    <div className="space-y-6">
      <Link href="/" className="text-sm text-teal-800 underline">
        ← All payments
      </Link>
      <Suspense fallback={<Skeleton height="h-96" />}>
        <Detail params={props.params} searchParams={props.searchParams} />
      </Suspense>
    </div>
  );
}

const NOTICES: Record<string, string> = {
  captured: "Captured.",
  canceled: "Canceled.",
  refunded: "Refunded.",
};

async function Detail({
  params,
  searchParams,
}: {
  params: PageProps<"/payments/[id]">["params"];
  searchParams: PageProps<"/payments/[id]">["searchParams"];
}) {
  const { id } = await params;
  const notice = NOTICES[first((await searchParams).done) ?? ""];
  const [payment, ledger] = await Promise.all([
    settle(apiGet<PaymentDetail>(`/payments/${encodeURIComponent(id)}`)),
    settle(apiGet<Ledger>(`/payments/${encodeURIComponent(id)}/ledger`)),
  ]);
  if ("error" in payment) {
    if (payment.error instanceof ApiError && payment.error.status === 404) {
      return (
        <Panel>
          <p className="text-sm">
            No payment <span className="font-mono">{id}</span> exists.
          </p>
        </Panel>
      );
    }
    return <Problem error={payment.error} />;
  }
  const p = payment.data;
  const left = p.amount - p.refunded_amount;
  const canCancel = p.status === "created" || p.status === "authorized";
  const canRefund = p.status === "captured" || p.status === "partially_refunded";

  return (
    <>
      {notice && (
        <p role="status" className="rounded-xl border border-teal-200 bg-teal-50 px-4 py-2 text-sm font-semibold text-teal-900">
          {notice}
        </p>
      )}
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="font-mono text-lg font-bold">{p.id}</h1>
          <p className="text-3xl font-extrabold tabular-nums">{formatMoney(p.amount, p.currency)}</p>
          {p.refunded_amount > 0 && (
            <p className="text-sm text-zinc-600">
              {formatMoney(p.refunded_amount, p.currency)} refunded, {formatMoney(left, p.currency)} left
            </p>
          )}
        </div>
        <Pill value={p.status} />
      </header>

      <div className="grid gap-4 lg:grid-cols-2">
        <Panel title="Details">
          <dl className="grid grid-cols-[8rem_1fr] gap-y-1 text-sm">
            <dt className="text-zinc-500">Provider</dt>
            <dd>{p.provider ?? "–"}</dd>
            <dt className="text-zinc-500">Provider reference</dt>
            <dd className="break-all font-mono text-xs">{p.provider_ref ?? "–"}</dd>
            <dt className="text-zinc-500">Description</dt>
            <dd>{p.description ?? "–"}</dd>
            <dt className="text-zinc-500">Created</dt>
            <dd>{formatTime(p.created_at)} UTC</dd>
            <dt className="text-zinc-500">Updated</dt>
            <dd>{formatTime(p.updated_at)} UTC</dd>
          </dl>
        </Panel>

        <Panel title="Actions">
          {!canCancel && !canRefund && p.status !== "authorized" && (
            <p className="text-sm text-zinc-600">Nothing more can be done with a {p.status.replaceAll("_", " ")} payment.</p>
          )}
          {p.status === "authorized" && (
            <ActionForm action={capturePayment.bind(null, p.id)} className="mb-3">
              <SubmitButton>Capture {formatMoney(p.amount, p.currency)}</SubmitButton>
            </ActionForm>
          )}
          {canCancel && (
            <ActionForm action={cancelPayment.bind(null, p.id)} className="mb-3">
              <SubmitButton tone="danger">Cancel payment</SubmitButton>
            </ActionForm>
          )}
          {canRefund && (
            <ActionForm action={refundPayment.bind(null, p.id)}>
              <label className="flex flex-wrap items-end gap-2 text-sm">
                <span className="flex flex-col gap-1">
                  <span className="text-xs text-zinc-500">
                    Refund amount in {p.currency} (empty = all {formatMoney(left, p.currency)} left)
                  </span>
                  <input
                    name="amount"
                    inputMode="decimal"
                    autoComplete="off"
                    placeholder={(left / 100).toFixed(2)}
                    className="h-9 w-40 rounded-lg border border-zinc-300 bg-white px-2 tabular-nums"
                  />
                </span>
                <SubmitButton tone="quiet">Refund</SubmitButton>
              </label>
            </ActionForm>
          )}
        </Panel>
      </div>

      <Panel title="Timeline">
        <ol className="space-y-3 border-l-2 border-zinc-200 pl-4">
          {p.events.map((e, i) => (
            <li key={i} className="relative">
              <span
                aria-hidden
                className={`absolute -left-[1.4rem] top-1.5 h-2.5 w-2.5 rounded-full ring-2 ring-white ${e.to_status === "failed" ? "bg-rose-600" : "bg-teal-600"}`}
              />
              <p className="text-sm font-semibold">
                {e.from_status === e.to_status ? "Note" : e.to_status.replaceAll("_", " ")}
              </p>
              {e.detail && <p className="text-sm text-zinc-700">{formatDetail(e.detail, p.currency)}</p>}
              <p className="text-xs text-zinc-500">{formatTime(e.created_at)} UTC</p>
            </li>
          ))}
        </ol>
      </Panel>

      <Panel title="Ledger">
        {"error" in ledger ? (
          <Problem error={ledger.error} />
        ) : ledger.data.transactions.length === 0 ? (
          <p className="text-sm text-zinc-600">No money has moved yet, so there are no ledger entries.</p>
        ) : (
          <div className="space-y-4">
            {ledger.data.transactions.map((tx) => (
              <div key={tx.id}>
                <p className="mb-1 text-xs font-semibold uppercase tracking-wide text-zinc-500">
                  {tx.kind} · {formatTime(tx.created_at)} UTC
                </p>
                <table className="w-full">
                  <thead>
                    <tr>
                      <Th>Account</Th>
                      <Th right>Debit</Th>
                      <Th right>Credit</Th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-zinc-100">
                    {tx.entries.map((e, i) => (
                      <tr key={i}>
                        <Td>{e.account.replaceAll("_", " ")}</Td>
                        <Td right>{e.side === "debit" ? formatMoney(e.amount, ledger.data.currency) : ""}</Td>
                        <Td right>{e.side === "credit" ? formatMoney(e.amount, ledger.data.currency) : ""}</Td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ))}
          </div>
        )}
      </Panel>
    </>
  );
}

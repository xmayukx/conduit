"use server";

// Server Functions are public endpoints: anything that reaches this dashboard can call them
// with any argument. So each one checks its input, and the dashboard itself must stay on a
// private network (it has no login).

import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";
import { apiPost } from "@/lib/api";
import type { ActionState } from "@/lib/action-state";
import { toMinorUnits } from "@/lib/format";
import type { RunResult } from "@/lib/types";

const PAYMENT_ID = /^pay_[0-9a-f]{1,32}$/;

function bad(id: string): ActionState | null {
  return PAYMENT_ID.test(id) ? null : { error: "That is not a payment id." };
}

// After a payment changes, its buttons may disappear (a refunded payment has none), so the
// confirmation cannot live in the form. It is shown by the page, chosen from a fixed list so
// a crafted link cannot put arbitrary text on the screen.
function done(id: string, notice: "captured" | "canceled" | "refunded"): never {
  revalidatePath(`/payments/${id}`);
  revalidatePath("/");
  redirect(`/payments/${id}?done=${notice}`);
}

export async function capturePayment(id: string): Promise<ActionState> {
  const invalid = bad(id);
  if (invalid) return invalid;
  const r = await apiPost(`/payments/${id}/capture`, { idempotent: true });
  if (!r.ok) return { error: r.message };
  done(id, "captured");
}

export async function cancelPayment(id: string): Promise<ActionState> {
  const invalid = bad(id);
  if (invalid) return invalid;
  const r = await apiPost(`/payments/${id}/cancel`, { idempotent: true });
  if (!r.ok) return { error: r.message };
  done(id, "canceled");
}

export async function refundPayment(
  id: string,
  _previous: ActionState,
  form: FormData,
): Promise<ActionState> {
  const invalid = bad(id);
  if (invalid) return invalid;
  const raw = String(form.get("amount") ?? "").trim();
  let body: { amount: number } | undefined;
  if (raw !== "") {
    const minor = toMinorUnits(raw);
    if (minor === null) return { error: "Enter an amount like 12.50, or leave it empty to refund everything left." };
    body = { amount: minor };
  }
  const r = await apiPost(`/payments/${id}/refund`, { body, idempotent: true });
  if (!r.ok) return { error: r.message };
  done(id, "refunded");
}

export async function reviewFinding(findingId: number): Promise<ActionState> {
  if (!Number.isInteger(findingId) || findingId < 1) return { error: "That is not a finding." };
  const r = await apiPost(`/reconciliation/findings/${findingId}/review`, { admin: true });
  if (!r.ok) return { error: r.message };
  revalidatePath("/reconciliation");
  revalidatePath("/");
  return { message: "Marked as reviewed." };
}

export async function runReconciliation(): Promise<ActionState> {
  const r = await apiPost<RunResult[]>("/reconciliation/runs", { admin: true });
  if (!r.ok) return { error: r.message };
  revalidatePath("/reconciliation");
  revalidatePath("/");
  const failed = r.data.filter((x) => x.status === "failed").map((x) => x.provider);
  const skipped = r.data.filter((x) => x.status === "skipped").length;
  const bits = [`Checked ${r.data.length - failed.length - skipped} provider(s).`];
  if (failed.length) bits.push(`Could not read the report of ${failed.join(", ")}.`);
  if (skipped) bits.push(`${skipped} already running.`);
  return failed.length ? { error: bits.join(" ") } : { message: bits.join(" ") };
}

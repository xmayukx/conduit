"use client";

import { useActionState, type ReactNode } from "react";
import { useFormStatus } from "react-dom";
import type { ActionState } from "@/lib/action-state";

export function SubmitButton({
  children,
  tone = "primary",
}: {
  children: ReactNode;
  tone?: "primary" | "quiet" | "danger";
}) {
  const { pending } = useFormStatus();
  const styles = {
    primary: "bg-teal-700 text-white hover:bg-teal-800",
    quiet: "border border-zinc-300 bg-white text-zinc-800 hover:bg-zinc-50",
    danger: "border border-rose-300 bg-white text-rose-800 hover:bg-rose-50",
  }[tone];
  return (
    <button
      type="submit"
      disabled={pending}
      className={`min-h-9 whitespace-nowrap rounded-full px-4 py-1.5 text-sm font-semibold disabled:opacity-60 focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-teal-600 ${styles}`}
    >
      {pending ? "Working…" : children}
    </button>
  );
}

/** A form that runs a Server Function and shows what came back. */
export function ActionForm({
  action,
  children,
  className = "",
}: {
  action: (previous: ActionState, form: FormData) => Promise<ActionState>;
  children: ReactNode;
  className?: string;
}) {
  const [state, run] = useActionState(action, {});
  return (
    <form action={run} className={className}>
      {children}
      <div aria-live="polite" className="mt-2 text-sm">
        {state.error && <p className="text-rose-800">{state.error}</p>}
        {state.message && <p className="text-teal-800">{state.message}</p>}
      </div>
    </form>
  );
}

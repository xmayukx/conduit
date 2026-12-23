import type { ReactNode } from "react";
import { ApiError } from "@/lib/api";
import { tone } from "@/lib/format";

export function Pill({ value, label }: { value: string; label?: string }) {
  return (
    <span
      className={`inline-block whitespace-nowrap rounded-full px-2.5 py-0.5 text-xs font-semibold ring-1 ring-inset ${tone(value)}`}
    >
      {label ?? value.replaceAll("_", " ")}
    </span>
  );
}

export function Panel({
  title,
  aside,
  children,
}: {
  title?: string;
  aside?: ReactNode;
  children: ReactNode;
}) {
  return (
    <section className="rounded-2xl border border-zinc-200 bg-white p-4 shadow-sm">
      {(title || aside) && (
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          {title && <h2 className="text-sm font-semibold text-zinc-700">{title}</h2>}
          {aside}
        </div>
      )}
      {children}
    </section>
  );
}

export function Skeleton({ height = "h-32" }: { height?: string }) {
  return (
    <div
      role="status"
      aria-label="Loading"
      className={`${height} animate-pulse rounded-2xl border border-zinc-200 bg-zinc-100`}
    />
  );
}

export function Problem({ error }: { error: unknown }) {
  const message = error instanceof ApiError ? error.message : "Something went wrong.";
  return (
    <div role="alert" className="rounded-2xl border border-rose-200 bg-rose-50 p-4 text-sm text-rose-900">
      <p className="font-semibold">Could not load this</p>
      <p>{message}</p>
    </div>
  );
}

/** Runs a request so one failing panel shows a message instead of breaking the page. */
export async function settle<T>(promise: Promise<T>): Promise<{ data: T } | { error: unknown }> {
  try {
    return { data: await promise };
  } catch (error) {
    return { error };
  }
}

export function first(value: string | string[] | undefined): string | undefined {
  return Array.isArray(value) ? value[0] : value;
}

export function Th({ children, right }: { children: ReactNode; right?: boolean }) {
  return (
    <th scope="col" className={`px-3 py-2 text-xs font-medium text-zinc-500 ${right ? "text-right" : "text-left"}`}>
      {children}
    </th>
  );
}

export function Td({
  children,
  right,
  mono,
}: {
  children: ReactNode;
  right?: boolean;
  mono?: boolean;
}) {
  return (
    <td
      className={`px-3 py-2 align-top text-sm ${right ? "text-right tabular-nums" : ""} ${mono ? "font-mono text-xs" : ""}`}
    >
      {children}
    </td>
  );
}

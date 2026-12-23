// Shapes returned by the Conduit API (see src/conduit/schemas.py).

export type Payment = {
  id: string;
  amount: number;
  currency: string;
  status: string;
  refunded_amount: number;
  description: string | null;
  provider: string | null;
  provider_ref: string | null;
  created_at: string;
  updated_at: string;
};

export type PaymentEvent = {
  from_status: string | null;
  to_status: string;
  detail: string | null;
  created_at: string;
};

export type PaymentDetail = Payment & { events: PaymentEvent[] };

export type PaymentPage = { items: Payment[]; total: number; limit: number; offset: number };

export type LedgerEntry = { account: string; side: "debit" | "credit"; amount: number };
export type LedgerTransaction = {
  id: number;
  kind: string;
  created_at: string;
  entries: LedgerEntry[];
};
export type Ledger = {
  payment_id: string;
  currency: string;
  transactions: LedgerTransaction[];
  totals: { account: string; debit: number; credit: number }[];
};

export type CurrencySummary = {
  currency: string;
  payments: number;
  captured_count: number;
  volume: number;
  refunded: number;
  net: number;
  failed: number;
  success_rate: number | null;
};

export type Summary = {
  hours: number;
  since: string;
  currencies: CurrencySummary[];
  failovers: number;
  reconciliation_open: number;
};

export type ProviderHealth = {
  name: string;
  currencies: string[];
  circuit: "closed" | "open" | "half_open";
  retry_after_seconds: number;
  window_seconds: number;
  calls: number;
  failures: number;
  success_rate: number | null;
  avg_latency_ms: number | null;
};

export type Finding = {
  id: number;
  provider: string;
  kind: string;
  payment_id: string | null;
  reference: string | null;
  expected: string;
  actual: string;
  detail: string;
  status: "open" | "reviewed" | "resolved";
  first_run_id: number;
  last_run_id: number;
  created_at: string;
  updated_at: string;
  reviewed_at: string | null;
};

export type FindingPage = { items: Finding[]; total: number; limit: number; offset: number };

export type Run = {
  id: number;
  provider: string;
  status: "running" | "ok" | "failed";
  window_start: string;
  window_end: string;
  started_at: string;
  finished_at: string | null;
  error: string | null;
  records_seen: number;
  payments_checked: number;
  findings_open: number;
};

export type ReconciliationSummary = {
  open: number;
  reviewed: number;
  by_kind: Record<string, number>;
  last_runs: Run[];
};

export type RunResult = {
  run_id: number | null;
  provider: string;
  status: "ok" | "failed" | "skipped";
  records_seen: number;
  payments_checked: number;
  findings_open: number;
  error: string | null;
};

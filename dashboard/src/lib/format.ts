// Money is stored as whole minor units (cents, paise). It is formatted here from integers,
// never through floating point, and amounts in different currencies are never added.

const SYMBOLS: Record<string, string> = { INR: "₹", USD: "$" };
const LOCALES: Record<string, string> = { INR: "en-IN", USD: "en-US" };

export function formatMoney(minor: number, currency: string): string {
  const negative = minor < 0;
  const abs = Math.abs(minor);
  const whole = Math.trunc(abs / 100);
  const cents = String(abs % 100).padStart(2, "0");
  const grouped = new Intl.NumberFormat(LOCALES[currency] ?? "en-US").format(whole);
  const symbol = SYMBOLS[currency] ?? `${currency} `;
  return `${negative ? "-" : ""}${symbol}${grouped}.${cents}`;
}

/** "12.50" -> 1250. Returns null for anything that is not a plain amount with up to 2 decimals. */
export function toMinorUnits(input: string): number | null {
  const match = /^(\d{1,9})(?:\.(\d{1,2}))?$/.exec(input.trim());
  if (!match) return null;
  const minor = Number(match[1]) * 100 + Number((match[2] ?? "").padEnd(2, "0") || "0");
  return minor > 0 ? minor : null;
}

/** Timeline notes written by the API say "refunded 3000" (minor units). Show them as money. */
export function formatDetail(detail: string, currency: string): string {
  return detail.replace(/\brefunded (\d+)\b/g, (_match, n: string) => `refunded ${formatMoney(Number(n), currency)}`);
}

export function formatPercent(rate: number | null): string {
  if (rate === null) return "–";
  return `${(Math.round(rate * 1000) / 10).toFixed(1)}%`;
}

/** "23 Dec, 06:34" in UTC, so a server and a browser always agree. */
export function formatTime(iso: string | null): string {
  if (!iso) return "–";
  const withZone = /(Z|[+-]\d\d:?\d\d)$/.test(iso) ? iso : `${iso}Z`;
  const d = new Date(withZone);
  if (Number.isNaN(d.getTime())) return iso;
  const date = d.toLocaleString("en-GB", { day: "numeric", month: "short", timeZone: "UTC" });
  const time = d.toLocaleString("en-GB", {
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
    timeZone: "UTC",
  });
  return `${date}, ${time}`;
}

const TONES = {
  good: "bg-teal-50 text-teal-800 ring-teal-200",
  warn: "bg-amber-50 text-amber-800 ring-amber-200",
  bad: "bg-rose-50 text-rose-800 ring-rose-200",
  info: "bg-violet-50 text-violet-800 ring-violet-200",
  quiet: "bg-zinc-100 text-zinc-700 ring-zinc-200",
} as const;

const STATUS_TONE: Record<string, keyof typeof TONES> = {
  captured: "good",
  authorized: "warn",
  created: "quiet",
  failed: "bad",
  canceled: "quiet",
  refunded: "info",
  partially_refunded: "info",
  ok: "good",
  open: "bad",
  reviewed: "warn",
  resolved: "quiet",
  skipped: "quiet",
  running: "warn",
  closed: "good",
  half_open: "warn",
};

export function tone(status: string): string {
  return TONES[STATUS_TONE[status] ?? "quiet"];
}

export const KIND_LABEL: Record<string, string> = {
  missing_in_conduit: "Money at provider, no payment here",
  missing_at_provider: "Payment here, no record at provider",
  amount_mismatch: "Amount differs",
  currency_mismatch: "Currency differs",
  status_mismatch: "Status differs",
  refund_mismatch: "Refund differs",
  duplicate_hold: "Money held twice",
  ledger_mismatch: "Ledger disagrees",
};

export function kindLabel(kind: string): string {
  return KIND_LABEL[kind] ?? kind.replaceAll("_", " ");
}

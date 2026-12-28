// Talks to the Conduit API. Used only from server code (pages and server actions), so the
// admin token never reaches the browser.

export const API_URL = process.env.API_URL ?? "http://localhost:8000";
const ADMIN_TOKEN = process.env.ADMIN_TOKEN ?? "";
const API_KEY = process.env.CONDUIT_API_KEY ?? "";

function auth(): Record<string, string> {
  return API_KEY ? { Authorization: `Bearer ${API_KEY}` } : {};
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

export function adminConfigured(): boolean {
  return ADMIN_TOKEN !== "";
}

type Query = Record<string, string | number | undefined | null>;

function url(path: string, query?: Query): string {
  const u = new URL(path, API_URL);
  for (const [key, value] of Object.entries(query ?? {})) {
    if (value !== undefined && value !== null && value !== "") u.searchParams.set(key, String(value));
  }
  return u.toString();
}

/** Turns an API error body ({detail} or {error, detail}) into a sentence. */
export function describeError(status: number, body: unknown): string {
  if (body && typeof body === "object" && "detail" in body) {
    const detail = (body as { detail: unknown }).detail;
    if (typeof detail === "string") return detail;
    if (Array.isArray(detail)) {
      return detail.map((d) => (d && typeof d.msg === "string" ? d.msg : String(d))).join("; ");
    }
  }
  return `The API answered with status ${status}`;
}

async function readBody(response: Response): Promise<unknown> {
  try {
    return await response.json();
  } catch {
    return null;
  }
}

export async function apiGet<T>(path: string, query?: Query): Promise<T> {
  let response: Response;
  try {
    response = await fetch(url(path, query), { cache: "no-store", headers: auth() });
  } catch {
    throw new ApiError(0, `Cannot reach the Conduit API at ${API_URL}`);
  }
  const body = await readBody(response);
  if (!response.ok) throw new ApiError(response.status, describeError(response.status, body));
  return body as T;
}

export type PostResult<T> = { ok: true; data: T } | { ok: false; status: number; message: string };

export async function apiPost<T>(
  path: string,
  options: { body?: unknown; admin?: boolean; idempotent?: boolean } = {},
): Promise<PostResult<T>> {
  const headers: Record<string, string> = { "Content-Type": "application/json", ...auth() };
  if (options.admin) headers["X-Admin-Token"] = ADMIN_TOKEN;
  if (options.idempotent) headers["Idempotency-Key"] = `dashboard-${crypto.randomUUID()}`;
  let response: Response;
  try {
    response = await fetch(url(path), {
      method: "POST",
      headers,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      cache: "no-store",
    });
  } catch {
    return { ok: false, status: 0, message: `Cannot reach the Conduit API at ${API_URL}` };
  }
  const data = await readBody(response);
  if (!response.ok) {
    const detail = describeError(response.status, data);
    const adminOff =
      options.admin &&
      ((response.status === 404 && detail === "Not Found") ||
        (response.status === 401 && detail === "Bad admin token"));
    return {
      ok: false,
      status: response.status,
      message: adminOff
        ? "The API refused the admin token. Set ADMIN_ENABLED=true and the same ADMIN_TOKEN on the API and the dashboard."
        : describeError(response.status, data),
    };
  }
  return { ok: true, data: data as T };
}

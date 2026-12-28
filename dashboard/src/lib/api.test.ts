import { afterEach, describe, expect, it, vi } from "vitest";

async function load(env: Record<string, string> = {}) {
  vi.resetModules();
  for (const [k, v] of Object.entries(env)) vi.stubEnv(k, v);
  return await import("./api");
}

function reply(status: number, body: unknown) {
  return vi.fn().mockResolvedValue(new Response(JSON.stringify(body), { status }));
}

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

describe("describeError", () => {
  it("reads the three shapes the API uses", async () => {
    const { describeError } = await load();
    expect(describeError(409, { error: "InvalidTransition", detail: "Cannot go from a to b" })).toBe(
      "Cannot go from a to b",
    );
    expect(describeError(422, { detail: [{ msg: "Input should be greater than 0" }] })).toBe(
      "Input should be greater than 0",
    );
    expect(describeError(500, null)).toBe("The API answered with status 500");
  });
});

describe("apiGet", () => {
  it("builds the URL from the configured API and drops empty filters", async () => {
    const { apiGet } = await load({ API_URL: "http://api:8000" });
    const fetchMock = reply(200, { items: [] });
    vi.stubGlobal("fetch", fetchMock);
    await apiGet("/payments", { status: "captured", q: "", provider: undefined, limit: 25, offset: 0 });
    const [called, init] = fetchMock.mock.calls[0];
    expect(called).toBe("http://api:8000/payments?status=captured&limit=25&offset=0");
    expect(init.cache).toBe("no-store");
  });

  it("raises an ApiError with the API's own words", async () => {
    const { apiGet, ApiError } = await load();
    vi.stubGlobal("fetch", reply(404, { error: "PaymentNotFound", detail: "pay_x" }));
    await expect(apiGet("/payments/pay_x")).rejects.toMatchObject({ status: 404, message: "pay_x" });
    await expect(apiGet("/payments/pay_x")).rejects.toBeInstanceOf(ApiError);
  });

  it("says plainly when the API cannot be reached", async () => {
    const { apiGet } = await load({ API_URL: "http://nowhere:1" });
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("fetch failed")));
    await expect(apiGet("/summary")).rejects.toMatchObject({
      status: 0,
      message: "Cannot reach the Conduit API at http://nowhere:1",
    });
  });
});

describe("apiPost", () => {
  it("sends the admin token only when asked, and a fresh idempotency key each time", async () => {
    const { apiPost } = await load({ ADMIN_TOKEN: "s3cret" });
    const fetchMock = reply(200, {});
    vi.stubGlobal("fetch", fetchMock);
    await apiPost("/payments/p/capture", { idempotent: true });
    await apiPost("/payments/p/capture", { idempotent: true });
    await apiPost("/reconciliation/runs", { admin: true });
    const [a, b, c] = fetchMock.mock.calls.map((call) => call[1].headers);
    expect(a["X-Admin-Token"]).toBeUndefined();
    expect(a["Idempotency-Key"]).toMatch(/^dashboard-/);
    expect(a["Idempotency-Key"]).not.toBe(b["Idempotency-Key"]);
    expect(c["X-Admin-Token"]).toBe("s3cret");
    expect(c["Idempotency-Key"]).toBeUndefined();
  });

  it("sends a JSON body", async () => {
    const { apiPost } = await load();
    const fetchMock = reply(200, {});
    vi.stubGlobal("fetch", fetchMock);
    await apiPost("/payments/p/refund", { body: { amount: 500 } });
    expect(fetchMock.mock.calls[0][1].body).toBe('{"amount":500}');
  });

  it("returns the answer, or the reason it failed, without throwing", async () => {
    const { apiPost } = await load();
    vi.stubGlobal("fetch", reply(200, { id: "p" }));
    expect(await apiPost("/x")).toEqual({ ok: true, data: { id: "p" } });
    vi.stubGlobal("fetch", reply(409, { error: "InvalidTransition", detail: "Cannot refund" }));
    expect(await apiPost("/x")).toEqual({ ok: false, status: 409, message: "Cannot refund" });
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("down")));
    expect(await apiPost("/x")).toMatchObject({ ok: false, status: 0 });
  });

  it("explains a refused admin token instead of showing a bare 404", async () => {
    const { apiPost } = await load();
    for (const [status, detail] of [[404, "Not Found"], [401, "Bad admin token"]] as const) {
      vi.stubGlobal("fetch", reply(status, { detail }));
      const result = await apiPost("/reconciliation/runs", { admin: true });
      expect(result).toMatchObject({ ok: false, status });
      expect((result as { message: string }).message).toContain("ADMIN_TOKEN");
    }
    vi.stubGlobal("fetch", reply(401, { detail: "Missing or wrong API key" }));
    const badKey = await apiPost("/reconciliation/runs", { admin: true });
    expect((badKey as { message: string }).message).toBe("Missing or wrong API key");
    vi.stubGlobal("fetch", reply(404, { detail: "No finding 7" }));
    const gone = await apiPost("/reconciliation/findings/7/review", { admin: true });
    expect((gone as { message: string }).message).toBe("No finding 7");
    vi.stubGlobal("fetch", reply(404, { detail: "No payment" }));
    const plain = await apiPost("/payments/x/capture");
    expect((plain as { message: string }).message).toBe("No payment");
  });
});

describe("adminConfigured", () => {
  it("is true only when a token is set", async () => {
    expect((await load({ ADMIN_TOKEN: "" })).adminConfigured()).toBe(false);
    expect((await load({ ADMIN_TOKEN: "x" })).adminConfigured()).toBe(true);
  });
});

// The whole life of a payment, many at once: create, capture, partly refund, read back.
// After the run the rig checks that the ledger still balances.
import http from "k6/http";
import { check } from "k6";
import { Counter } from "k6/metrics";
import { BASE, arrival, createPayment, headers, newKey } from "./lib.js";

const wrong = new Counter("wrong_answers");
export const options = {
  scenarios: { flow: arrival(Number(__ENV.RATE || 50), __ENV.DURATION || "30s", 3000) },
};

export default function () {
  const c = createPayment();
  if (!check(c, { "created": (r) => r.status === 201 })) return wrong.add(1);
  const p = c.json();
  const cap = http.post(`${BASE}/payments/${p.id}/capture`, null, { headers: headers(newKey()), tags: { step: "capture" } });
  if (!check(cap, { "captured": (r) => r.status === 200 && r.json("status") === "captured" })) return wrong.add(1);
  const part = Math.max(1, Math.floor(p.amount / 3));
  const ref = http.post(`${BASE}/payments/${p.id}/refund`, JSON.stringify({ amount: part }), { headers: headers(newKey()), tags: { step: "refund" } });
  if (!check(ref, { "partly refunded": (r) => r.status === 200 && r.json("refunded_amount") === part })) return wrong.add(1);
  const got = http.get(`${BASE}/payments/${p.id}`, { tags: { step: "read" } });
  if (!check(got, { "read back": (r) => r.status === 200 && r.json("status") === "partially_refunded" })) wrong.add(1);
}

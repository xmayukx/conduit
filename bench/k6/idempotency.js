// The same request sent 10 times at once, with one Idempotency-Key. Exactly one payment may
// exist afterwards. The rig compares the database and the fake provider with the count here.
import http from "k6/http";
import { check } from "k6";
import { Counter } from "k6/metrics";
import { BASE, headers, newKey, randomPayment } from "./lib.js";

const SENDS = 10;
const conflicting = new Counter("conflicting_payment_ids");
const keysUsed = new Counter("keys_used");
export const options = {
  scenarios: {
    dupes: { executor: "shared-iterations", vus: 50, iterations: Number(__ENV.KEYS || 300), maxDuration: "5m" },
  },
};

export default function () {
  const key = newKey();
  const body = JSON.stringify(randomPayment());
  keysUsed.add(1);
  const reqs = [];
  for (let i = 0; i < SENDS; i++) {
    reqs.push(["POST", `${BASE}/payments`, body, { headers: headers(key), tags: { step: "create" } }]);
  }
  const res = http.batch(reqs);
  const ids = new Set();
  let answered = 0;
  for (const r of res) {
    if (r.status === 200 || r.status === 201) { ids.add(r.json("id")); answered++; }
    // 409 = "the first copy is still running, try again": an allowed answer, never a second payment.
  }
  check(res, { "at least one copy got the real answer": () => answered >= 1 });
  if (ids.size > 1) conflicting.add(1);
}

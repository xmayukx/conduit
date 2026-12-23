import http from "k6/http";

export const BASE = __ENV.BASE_URL || "http://api:8000";
const RUN = __ENV.RUN_ID || "run";

export function newKey() {
  return `${RUN}-${__VU}-${__ITER}-${Math.random().toString(36).slice(2, 10)}`;
}

export function headers(key) {
  return { "Content-Type": "application/json", "Idempotency-Key": key };
}

// A random amount in a random supported currency. Minor units: 1.00 to 500.00.
export function randomPayment() {
  return {
    amount: 100 + Math.floor(Math.random() * 49900),
    currency: Math.random() < 0.5 ? "usd" : "inr",
  };
}

export function createPayment(key, body) {
  return http.post(`${BASE}/payments`, JSON.stringify(body || randomPayment()), {
    headers: headers(key || newKey()),
    tags: { step: "create" },
  });
}

export function arrival(rate, duration, maxVUs) {
  return {
    executor: "constant-arrival-rate",
    rate,
    timeUnit: "1s",
    duration,
    preAllocatedVUs: Math.min(maxVUs, Math.max(50, Math.round(rate / 2))),
    maxVUs,
  };
}

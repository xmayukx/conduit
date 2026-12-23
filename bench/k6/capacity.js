// How many create-payment requests per second can Conduit take, and how fast does it answer?
//   k6 run -e RATE=200 -e DURATION=30s capacity.js
import { check } from "k6";
import { Counter } from "k6/metrics";
import { arrival, createPayment } from "./lib.js";

const wrong = new Counter("wrong_answers");
export const options = {
  scenarios: { create: arrival(Number(__ENV.RATE || 100), __ENV.DURATION || "30s", 3000) },
};

export default function () {
  const r = createPayment();
  const ok = check(r, {
    "created": (res) => res.status === 201,
    "authorized": (res) => res.status === 201 && res.json("status") === "authorized",
  });
  if (!ok) wrong.add(1);
}

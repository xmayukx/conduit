// A steady trickle of create-payment calls while the rig breaks the provider. The rig
// reads the timeline afterwards; this script only has to keep sending and write down what came back.
import { check } from "k6";
import { Counter } from "k6/metrics";
import { arrival, createPayment } from "./lib.js";

const served = new Counter("served");
export const options = {
  scenarios: { steady: arrival(Number(__ENV.RATE || 50), __ENV.DURATION || "120s", 4000) },
};

export default function () {
  const r = createPayment();
  const ok = r.status === 201 && r.json("status") === "authorized";
  check(r, { "authorized": () => ok });
  served.add(1, { ok: String(ok), provider: r.status === 201 ? r.json("provider") : "none" });
}

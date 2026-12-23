import { describe, expect, it } from "vitest";
import {
  formatDetail,
  formatMoney,
  formatPercent,
  formatTime,
  kindLabel,
  KIND_LABEL,
  toMinorUnits,
  tone,
} from "./format";

describe("formatMoney", () => {
  it("shows minor units as major units with two decimals", () => {
    expect(formatMoney(12999, "USD")).toBe("$129.99");
    expect(formatMoney(5, "USD")).toBe("$0.05");
    expect(formatMoney(100, "USD")).toBe("$1.00");
    expect(formatMoney(0, "USD")).toBe("$0.00");
  });

  it("groups digits the way each currency is normally written", () => {
    expect(formatMoney(123456789, "USD")).toBe("$1,234,567.89");
    expect(formatMoney(123456789, "INR")).toBe("₹12,34,567.89"); // lakh grouping
    expect(formatMoney(5000, "INR")).toBe("₹50.00");
  });

  it("is exact for amounts where floating point would drift", () => {
    expect(formatMoney(10_000_000_029, "USD")).toBe("$100,000,000.29");
    expect(formatMoney(100_000_000_001, "USD")).toBe("$1,000,000,000.01");
  });

  it("keeps the sign and falls back to the currency code", () => {
    expect(formatMoney(-250, "USD")).toBe("-$2.50");
    expect(formatMoney(1050, "EUR")).toBe("EUR 10.50");
  });
});

describe("toMinorUnits", () => {
  it("reads plain amounts", () => {
    expect(toMinorUnits("12.50")).toBe(1250);
    expect(toMinorUnits("12.5")).toBe(1250);
    expect(toMinorUnits("12")).toBe(1200);
    expect(toMinorUnits("0.07")).toBe(7);
    expect(toMinorUnits(" 3.10 ")).toBe(310);
  });

  it("is exact where 0.1 + 0.2 style sums are not", () => {
    expect(toMinorUnits("19.99")).toBe(1999);
    expect(toMinorUnits("1.15")).toBe(115);
    expect(toMinorUnits("4.35")).toBe(435);
  });

  it("refuses anything else", () => {
    for (const bad of ["", "abc", "-1", "0", "0.00", "1.234", "1,5", "1e3", "$5", "5.", ".5", "9999999999"]) {
      expect(toMinorUnits(bad), bad).toBeNull();
    }
  });
});

describe("formatDetail", () => {
  it("turns refund amounts in timeline notes into money", () => {
    expect(formatDetail("refunded 3000", "USD")).toBe("refunded $30.00");
    expect(formatDetail("refunded 50000", "INR")).toBe("refunded ₹500.00");
    expect(formatDetail("webhook stripe: charge.refunded (refunded 9999)", "USD")).toBe(
      "webhook stripe: charge.refunded (refunded $99.99)",
    );
  });
  it("leaves every other note alone", () => {
    for (const note of ["authorized by provider", "expired: not paid within 30 minutes", "card_declined (tried stripe, mock)", "refunded in full"]) {
      expect(formatDetail(note, "USD")).toBe(note);
    }
  });
});

describe("formatPercent", () => {
  it("rounds to one decimal", () => {
    expect(formatPercent(1)).toBe("100.0%");
    expect(formatPercent(0.8571)).toBe("85.7%");
    expect(formatPercent(0)).toBe("0.0%");
  });
  it("shows a dash when there is nothing to measure", () => {
    expect(formatPercent(null)).toBe("–");
  });
});

describe("formatTime", () => {
  it("shows UTC whether or not the server sent a zone", () => {
    expect(formatTime("2026-12-23T06:34:16Z")).toBe("23 Dec, 06:34");
    expect(formatTime("2026-12-23T06:34:16")).toBe("23 Dec, 06:34");
    expect(formatTime("2026-12-23T06:34:16.123456+00:00")).toBe("23 Dec, 06:34");
  });
  it("copes with nothing and with nonsense", () => {
    expect(formatTime(null)).toBe("–");
    expect(formatTime("soon")).toBe("soon");
  });
});

describe("tone and labels", () => {
  it("gives every payment status a colour and an unknown one a quiet default", () => {
    for (const s of ["captured", "authorized", "failed", "refunded", "canceled", "created"]) {
      expect(tone(s)).toContain("bg-");
    }
    expect(tone("captured")).not.toBe(tone("failed"));
    expect(tone("something-new")).toBe(tone("canceled"));
  });

  it("names every kind of reconciliation finding in plain words", () => {
    expect(Object.keys(KIND_LABEL)).toHaveLength(8);
    expect(kindLabel("duplicate_hold")).toBe("Money held twice");
    expect(kindLabel("brand_new_kind")).toBe("brand new kind");
  });
});

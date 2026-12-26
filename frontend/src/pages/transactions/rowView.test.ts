import { describe, expect, it } from "vitest";

import { badges, langOf, why } from "./rowView";
import { tx } from "./testFixtures";

const kinds = (row: ReturnType<typeof tx>, outside: boolean) =>
  badges(row, outside).map((b) => b.kind);

describe("badges", () => {
  it("say which way money crossed, through the bank for an outside account", () => {
    expect(kinds(tx(1, { direction: "in" }), false)).toEqual(["into"]);
    expect(kinds(tx(1, { direction: "out" }), false)).toEqual(["outOf"]);
    expect(kinds(tx(1, { direction: "in" }), true)).toEqual(["fromBank"]);
    expect(kinds(tx(1, { direction: "out", type: "SELL" }), true)).toEqual(["toBank"]);
    expect(kinds(tx(1), true)).toEqual([]);
  });

  it("never call units moving out of an outside account money paid to the bank", () => {
    const transfer = tx(1, { type: "SECURITY_TRANSFER_OUT", direction: "out" });
    expect(kinds(transfer, true)).toEqual(["outOf"]);
  });

  it("mark a row typed in a property's form", () => {
    const [badge] = badges(tx(1, { typed: true }), false);
    expect(badge?.kind).toBe("typed");
    expect(badge?.tip).toBe("transactions.badges.typedTip");
    expect(kinds(tx(1, { typed: false }), false)).toEqual([]);
  });

  it("mark manual and corrected rows, a correction once", () => {
    expect(kinds(tx(1, { manual: true }), false)).toEqual(["manual"]);
    expect(kinds(tx(1, { manual: true, corrected: true, direction: "in" }), false)).toEqual([
      "into",
      "corrected",
    ]);
    const [badge] = badges(tx(1, { manual: true }), false);
    expect(badge?.tip).toBe("transactions.badges.manualTip");
  });
});

describe("estimated rows", () => {
  it("are tagged, whatever estimated them, and reported rows are not", () => {
    expect(kinds(tx(1, { estimate: "track" }), false)).toEqual(["estimated"]);
    expect(kinds(tx(1, { estimate: "unreported" }), false)).toEqual(["estimated"]);
    expect(kinds(tx(1, { estimate: null }), false)).toEqual([]);
  });
});

describe("how a row counts", () => {
  it("is explained by what it is", () => {
    expect(why(tx(1), false)).toBe("internal");
    expect(why(tx(1, { direction: "in" }), true)).toBe("outside");
    expect(why(tx(1, { type: "INSURANCE", direction: "out" }), false)).toBe("insurance");
    expect(why(tx(1, { type: "CASH_DEPOSIT", direction: "in" }), false)).toBe("deposit");
    expect(why(tx(1, { type: "CASH_WITHDRAWAL", direction: "out" }), false)).toBe("withdraw");
  });

  it("tells a transfer between the portfolio's accounts from one that isn't paired", () => {
    const out = tx(1, { type: "SECURITY_TRANSFER_OUT", direction: "out" });
    const into = tx(2, { type: "SECURITY_TRANSFER_IN", direction: "in" });
    expect(why(out, true)).toBe("transferOut");
    expect(why(into, false)).toBe("transferIn");
    expect(why({ ...out, paired: true }, true)).toBe("transferPaired");
    // Confirmed, but its sides fall on different days: nothing left to confirm.
    expect(why({ ...out, transfer_ref: "pair-1" }, true)).toBe("transferConfirmed");
  });
});

describe("cash moved between the portfolio's accounts", () => {
  it("is told from a lone deposit or withdrawal", () => {
    const out = tx(1, { type: "CASH_WITHDRAWAL", direction: "out" });
    expect(why(out, false)).toBe("withdraw");
    expect(why({ ...out, paired: true }, false)).toBe("cashPaired");
    // Confirmed, but a later report changed a side: each counts on its own day.
    expect(why({ ...out, transfer_ref: "cash-1-2" }, false)).toBe("cashConfirmed");
  });
});

describe("a property's mortgage payment", () => {
  it("has its own explanation", () => {
    const payment = tx(1, {
      type: "CASH_DEPOSIT",
      property_item: "mortgage_payment",
      direction: "in",
    });
    expect(why(payment, false)).toBe("propertyMortgage");
  });
});

describe("the income tax on a property's rent", () => {
  it("is told from a running cost, and a refund from rent", () => {
    const paid = tx(1, { type: "TAX", property_item: "income_tax", direction: "in" });
    const back = tx(2, {
      type: "TAX_REFUND",
      property_item: "income_tax_refund",
      direction: "out",
    });
    expect(why(paid, false)).toBe("propertyIncomeTax");
    expect(why(back, false)).toBe("propertyTaxRefund");
    // Withheld by a manager: it moved the cash held there.
    expect(why({ ...paid, direction: null }, false)).toBe("propertyHeld");
  });
});

describe("raw values", () => {
  it("are tagged Hebrew or English", () => {
    expect(langOf("קניה רצף")).toBe("he");
    expect(langOf("Deposits/Withdrawals")).toBe("en");
  });
});

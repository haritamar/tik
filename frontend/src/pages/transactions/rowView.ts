import type { TokenName } from "../../theme/theme";
import type { Transaction } from "./txApi";

// What a row shows besides its numbers: its badges and why it counts as it does. The API says
// whether a row is external and which way; this only picks the words for it.

export type BadgeKind =
  "into" | "outOf" | "fromBank" | "toBank" | "manual" | "typed" | "corrected" | "estimated";

export interface Badge {
  kind: BadgeKind;
  /** The i18n key of its tooltip. */
  tip: string;
  fg: TokenName;
  bg: TokenName;
}

const TRANSFERS = new Set(["SECURITY_TRANSFER_IN", "SECURITY_TRANSFER_OUT"]);
const CASH_MOVES = new Set(["CASH_DEPOSIT", "CASH_WITHDRAWAL"]);

/** `outside`: the account's cash lives in a linked bank account (Otsar). */
export function badges(t: Transaction, outside: boolean): Badge[] {
  const out: Badge[] = [];
  // Through the bank: money that went straight from or to checking (not a transfer of units).
  const bank = outside && !TRANSFERS.has(t.type);
  if (t.direction === "in")
    out.push({
      kind: bank ? "fromBank" : "into",
      tip: bank ? "transactions.badges.fromBankTip" : "transactions.legend",
      fg: "flow-in",
      bg: "flow-in-soft",
    });
  if (t.direction === "out")
    out.push({
      kind: bank ? "toBank" : "outOf",
      tip: bank ? "transactions.badges.toBankTip" : "transactions.legend",
      fg: "flow-out",
      bg: "flow-out-soft",
    });
  if (t.corrected)
    out.push({
      kind: "corrected",
      tip: "transactions.badges.correctedTip",
      fg: "fixed",
      bg: "fixed-soft",
    });
  else if (t.manual)
    out.push({
      kind: "manual",
      tip: "transactions.badges.manualTip",
      fg: "manual",
      bg: "manual-soft",
    });
  if (t.typed)
    out.push({
      kind: "typed",
      tip: "transactions.badges.typedTip",
      fg: "manual",
      bg: "manual-soft",
    });
  if (t.estimate)
    out.push({
      kind: "estimated",
      tip: "transactions.badges.estimatedTip",
      fg: "warn",
      bg: "warn-soft",
    });
  return out;
}

export type Why =
  | "internal"
  | "transferPaired"
  | "transferConfirmed"
  | "cashPaired"
  | "cashConfirmed"
  | "transferIn"
  | "transferOut"
  | "outside"
  | "insurance"
  | "deposit"
  | "withdraw"
  | "propertyCosts"
  | "propertyImprovement"
  | "propertyMortgage"
  | "propertyHeld"
  | "propertyPaid"
  | "propertyReceived"
  | "propertyIncomeTax"
  | "propertyTaxRefund"
  | "propertyDeposit"
  | "propertyWithdrawal";

/** Why a property's row counts as it does: straight to or from the owner, or through the cash a
 * manager holds for them. */
function whyProperty(t: Transaction): Why {
  if (t.property_item === "improvement") return "propertyImprovement";
  if (t.property_item === "purchase_costs") return "propertyCosts";
  if (t.property_item === "mortgage_payment") return "propertyMortgage";
  if (t.property_item === "deposit") return "propertyDeposit";
  if (t.property_item === "withdrawal") return "propertyWithdrawal";
  if (!t.direction) return "propertyHeld";
  if (t.property_item === "income_tax") return "propertyIncomeTax";
  if (t.property_item === "income_tax_refund") return "propertyTaxRefund";
  return t.direction === "in" ? "propertyPaid" : "propertyReceived";
}

/** Which explanation of how the row counts in returns (`transactions.why.<key>`). */
export function why(t: Transaction, outside: boolean): Why {
  if (t.property_item) return whyProperty(t);
  if (!t.direction) return "internal";
  if (TRANSFERS.has(t.type)) {
    if (t.paired) return "transferPaired";
    // Confirmed between the portfolio's accounts, but its sides don't line up (different days,
    // or a re-import changed one): each side counts at market value, nothing left to confirm.
    if (t.transfer_ref) return "transferConfirmed";
    return t.type === "SECURITY_TRANSFER_IN" ? "transferIn" : "transferOut";
  }
  if (CASH_MOVES.has(t.type) && !outside) {
    // Cash moved between the portfolio's accounts, as confirmed on the Data page.
    if (t.paired) return "cashPaired";
    if (t.transfer_ref) return "cashConfirmed";
  }
  if (outside) return "outside";
  if (t.type === "INSURANCE") return "insurance";
  return t.direction === "in" ? "deposit" : "withdraw";
}

/** A raw value's language, for screen readers and fonts: Latin text is English. */
export function langOf(text: string): "en" | "he" {
  return /[֐-׿]/.test(text) ? "he" : "en";
}

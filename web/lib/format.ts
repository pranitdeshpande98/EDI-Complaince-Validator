export const usd = (v: string | number | null | undefined, digits = 2) =>
  v === null || v === undefined || v === "" ? "—"
    : Number(v).toLocaleString("en-US", { style: "currency", currency: "USD", minimumFractionDigits: digits,
                                          maximumFractionDigits: digits });

export const day = (v: string | null | undefined) =>
  v ? new Date(v.length === 10 ? `${v}T12:00:00` : v).toLocaleDateString("en-US", { month: "short", day: "numeric" }) : "—";

export const when = (v: string | null | undefined) =>
  v ? new Date(v).toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }) : "—";

const WORDS: Record<string, string> = {
  EARLY_WARNING: "Early warning", BLOCKED_ORDER: "Blocked order", BILLING_CHECK: "Billing check",
  NEW: "New", ANALYZING: "Analysing", AWAITING_HUMAN: "Waiting for you", READY_FOR_REVIEW: "Ready for review",
  APPROVED: "Conclusion approved", SENT: "Email sent", CLOSED: "Closed", ESCALATED: "Needs a person",
  ERROR: "Agent error", WAITING_FOR_LLM: "Model unavailable", JUDGING: "Checking",
  CUSTOMER_ERROR: "Customer price error", UOM_MISMATCH: "Unit of measure mismatch", MISSING_TARIFF: "Tariff missing",
  EXPIRED_OR_MISSING_ALLOWANCE: "Allowance expired or not taken", ALLOWANCE_APPLICABILITY: "Allowance does not apply",
  ALLOWANCE_DROPPED_IN_MAPPING: "Allowance dropped by the EDI map", MAPPING_ERROR_OTHER: "EDI map error",
  ROUNDING: "Rounding", PRICE_MAINTAINED_AFTER_ORDER: "Price entered after the order",
  CONTACT_CUSTOMER: "Contact the customer", RELEASE_AS_IS: "Release as is", FIX_PRICE_SHEET: "Fix the price sheet",
  FIX_CLEO_MAP: "Fix the Cleo map", REPRICE_ORDER: "Reprice the order", NO_ACTION: "No action", ESCALATE: "Ask a person",
  HIGH_AMOUNT: "High amount", LOW_CONFIDENCE: "Low confidence", JUDGE_FAILED: "Review failed",
  UNKNOWN_PARTY: "Unknown party", UNKNOWN_EDI_PATTERN: "Unknown EDI pattern", NO_PRICE_ROW: "No price row",
  PRICE_NOT_SENT: "No price on the order", UNKNOWN_ITEM: "Unknown item", EDI_MISSING: "EDI file missing",
  SALES_REP: "Sales rep", PRICING_MGR: "Pricing manager", AR_ANALYST: "AR analyst", EDI_IT: "EDI / IT", ADMIN: "Admin",
};
export const say = (code: string | null | undefined) => (code ? WORDS[code] ?? code.toLowerCase().replace(/_/g, " ") : "—");

/** Agent text can name codes (MISSING_TARIFF, COMBINED); show them in the same words as the tags. */
export const plain = (text: string) =>
  text.replace(/\b[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+\b|\bCOMBINED\b/g, (code) =>
    code === "COMBINED" ? "a combination of causes" : say(code).toLowerCase());

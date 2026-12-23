import type { Language } from "../../i18n";

// What `stage_rows` answers, as far as the view reads it: `Staged` in tik/connector/rows.py, and
// `RowsView` in tik/connector/view.py, which only the view gets. An assistant may drop the second,
// or keep an older copy of this page: whatever may be missing is optional here.
// `backend/tests/api/test_connector_view.py` reads `sample.json` with those models.

export const ROWS_KEY = "tik/rows";

export interface ViewNote {
  code: string;
  params: Record<string, string | number>;
  text: string;
}

export interface ViewRow {
  number: number;
  day?: string;
  action?: string;
  security?: string;
  name?: string;
  quantity?: string;
  price?: string;
  amount?: string;
  currency?: string;
  fee?: string;
  tax?: string;
  through?: string;
  note?: string;
  source_text?: string;
  unclear?: string[];
}

export interface RowsView {
  language: Language;
  source: string;
  of_property: boolean;
  rows: ViewRow[];
  more_rows: number;
  to_settle: ViewNote[];
  notes: ViewNote[];
}

export interface AskedAlike {
  row: number;
  where: "saved" | "waiting" | "same_batch";
  day: string;
  action: string;
  property_item: string | null;
  security: string | null;
  units: string | null;
  amount: string;
  currency: string;
}

export interface Staged {
  status: "waiting" | "already_waiting" | "already_saved";
  account: { name: string };
  rows: number;
  asked_about: AskedAlike[];
  asked_about_more: number;
  totals_differ: { what: string; currency: string; stated: string; rows_come_to: string }[];
  to_settle: string[];
  notes: string[];
  approve_at: string;
}

export interface RowsAnswer {
  structuredContent: Staged;
  _meta?: { [ROWS_KEY]?: RowsView };
}

/** Whether a tool's result is one this page can show. */
export function isAnswer(result: object): result is RowsAnswer {
  const said = (result as { structuredContent?: Partial<Staged> | null }).structuredContent;
  return (
    typeof said === "object" &&
    said !== null &&
    typeof said.approve_at === "string" &&
    typeof said.account?.name === "string" &&
    Array.isArray(said.asked_about)
  );
}

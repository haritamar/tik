import type { Import } from "./dataApi";
import type { NoteData } from "./Notice";

// The import steps of one staged file (Import pipeline), derived from the API's answer alone,
// so a file left half-way resumes where it stopped. Pure: the components only render this.

/** With more files than this waiting, each is one line that opens. */
export const OPEN_CARDS = 3;

export type StepId = "source" | "account" | "dates" | "actions" | "preview" | "removals";

/**
 * done: settled. ask: the portfolio's turn. wait: comes once an earlier step is settled.
 */
export type StepState = "done" | "ask" | "wait";

export interface Step {
  id: StepId;
  state: StepState;
  /** For `dates`: a suggestion to confirm, nothing to go on yet, or too short for the rows. */
  reason?: "confirm" | "set" | "widen";
}

/** One thing that still stops the file from being saved: a step to settle, or a refusal. */
export type Need =
  { kind: "step"; step: Step } | { kind: "conflict"; note: NoteData; index: number };

export interface ImportFlow {
  steps: Step[];
  /** The first step waiting for the portfolio, if any. */
  current: StepId | null;
  /** UNKNOWN actions keep the file out of every number until answered. */
  held: boolean;
  /** Many existing rows would go: committing must say so. */
  needsRemovals: boolean;
  /** What the server still refuses beyond the steps above (translated by its code). */
  conflicts: NoteData[];
  /** What still stops it from being saved, in the order the card shows it. */
  needs: Need[];
  canCommit: boolean;
}

/** How a staged file stands, in one word, for its line in a long list. */
export type Standing = "ready" | "ask" | "replaces" | "blocked" | "saving";

export function standing(imp: Import): Standing {
  if (imp.in_run) return "saving";
  if (imp.preview?.ready) return "ready";
  const { current } = importFlow(imp);
  if (current !== null && current !== "removals") return "ask";
  return (imp.preview?.blockers.length ?? 1) > 0 ? "blocked" : "replaces";
}

/** The rows (or values, or sales) that a note names by number, as a prepared card lists them. */
export function namedRows(note: NoteData): number[] {
  const { rows } = note.params;
  return typeof rows === "string" ? rows.split(", ").map(Number).filter(Number.isInteger) : [];
}

/** The server's conflict when the file has rows outside the period that was set. */
export function outsidePeriod(imp: Import): NoteData | undefined {
  return imp.preview?.conflicts.find((c) => c.code === "rows_outside_period");
}

/**
 * The period the dates step starts from. One too short for the file is widened to its first and
 * last rows; where it doesn't meet them at all (a wrong year, say) theirs replaces it, as joining
 * the two would say the file covers the time between them.
 */
export function startingPeriod(imp: Import): { from: string; to: string } {
  const from = imp.period_from ?? "";
  const to = imp.period_to ?? "";
  const { first, last } = outsidePeriod(imp)?.params ?? {};
  if (typeof first !== "string" || typeof last !== "string") return { from, to };
  if (to < first || from > last) return { from: first, to: last };
  return { from: from < first ? from : first, to: to > last ? to : last };
}

function datesStep(imp: Import): Step {
  // Rows an assistant prepared have no period of their own to ask for (the days they cover, if
  // they give any, are stated and not edited here), and no holdings date.
  if (imp.preview?.added != null || imp.preview?.values != null || imp.preview?.sales != null)
    return { id: "dates", state: "done" };
  if (imp.report_kind === "holdings") {
    if (imp.as_of === null) return { id: "dates", state: "ask", reason: "set" };
    if (imp.as_of_source === "file") return { id: "dates", state: "ask", reason: "confirm" };
    return { id: "dates", state: "done" };
  }
  if (imp.period_from === null || imp.period_to === null)
    return { id: "dates", state: "ask", reason: "set" };
  if (outsidePeriod(imp)) return { id: "dates", state: "ask", reason: "widen" };
  // A period guessed from the rows' dates is the portfolio's to confirm, as the CLI asks.
  if (imp.period_source === "suggested") return { id: "dates", state: "ask", reason: "confirm" };
  return { id: "dates", state: "done" };
}

export function importFlow(imp: Import, removalsConfirmed = false): ImportFlow {
  const preview = imp.preview;
  const unknown = preview?.unknown_actions.length ?? 0;
  const account: Step = { id: "account", state: imp.account_id === null ? "ask" : "done" };
  const dates = datesStep(imp);
  const actions: Step = { id: "actions", state: unknown > 0 ? "ask" : "done" };
  const ready = account.state === "done" && dates.state === "done";
  const conflicts = preview?.conflicts ?? [];
  // The diff needs the account and the period; a holdings file's counts need the account. A
  // conflict can leave no diff: it is what there is to show.
  const previewReady =
    ready &&
    (imp.report_kind === "holdings" ||
      preview?.diff != null ||
      preview?.values != null ||
      preview?.sales != null ||
      preview?.mortgage != null ||
      conflicts.length > 0);
  const needsRemovals = preview?.diff?.warning ?? false;

  const steps: Step[] = [
    { id: "source", state: "done" },
    account,
    dates,
    actions,
    { id: "preview", state: previewReady ? "done" : "wait" },
  ];
  if (needsRemovals) {
    steps.push({
      id: "removals",
      state: removalsConfirmed ? "done" : previewReady ? "ask" : "wait",
    });
  }
  const asked = steps.filter((s) => s.state === "ask");
  const current = asked[0]?.id ?? null;
  const canCommit =
    imp.status === "staged" &&
    steps.every((s) => s.state === "done") &&
    (preview?.blockers.length ?? 1) === 0;
  const stepNeeds = (these: Step[]): Need[] => these.map((step) => ({ kind: "step", step }));
  const needs: Need[] = canCommit
    ? []
    : [
        ...stepNeeds(asked.filter((s) => s.id !== "removals")),
        // Only the conflicts the card shows: before the preview is there, a step comes first.
        ...(previewReady
          ? conflicts.map((note, index): Need => ({ kind: "conflict", note, index }))
          : []),
        ...stepNeeds(asked.filter((s) => s.id === "removals")),
      ];
  return {
    steps,
    current,
    held: imp.status === "staged" && unknown > 0,
    needsRemovals,
    conflicts,
    needs,
    canCommit,
  };
}

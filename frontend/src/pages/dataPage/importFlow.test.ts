import { describe, expect, it } from "vitest";

import type { Import } from "./dataApi";
import { importFlow, namedRows, standing, startingPeriod } from "./importFlow";
import { addedBatch, diff, staged, stagedBatch } from "./testFixtures";

const states = (imp: Import, removals = false) =>
  Object.fromEntries(importFlow(imp, removals).steps.map((s) => [s.id, s.state]));

describe("importFlow", () => {
  it("lets a settled transactions file be committed", () => {
    const flow = importFlow(staged());
    expect(flow.steps.map((s) => s.id)).toEqual([
      "source",
      "account",
      "dates",
      "actions",
      "preview",
    ]);
    expect(flow.current).toBeNull();
    expect(flow.canCommit).toBe(true);
    expect(flow.held).toBe(false);
  });

  it("asks for the account first, and the preview waits for it", () => {
    const imp = staged({ account_id: null }, { diff: null, blockers: ["assign an account"] });
    const flow = importFlow(imp);
    expect(flow.current).toBe("account");
    expect(states(imp)).toMatchObject({ account: "ask", preview: "wait" });
    expect(flow.canCommit).toBe(false);
    expect(flow.conflicts).toEqual([]);
  });

  it("asks to confirm a suggested period, and to set a missing one", () => {
    const suggested = importFlow(staged({ period_source: "suggested" }));
    expect(suggested.steps[2]).toEqual({ id: "dates", state: "ask", reason: "confirm" });
    expect(suggested.canCommit).toBe(false);
    const missing = importFlow(staged({ period_from: null, period_to: null }, { diff: null }));
    expect(missing.steps[2]).toEqual({ id: "dates", state: "ask", reason: "set" });
  });

  it("asks to confirm a holdings date taken from the file, or to set one", () => {
    const holdings = { report_kind: "holdings" as const, period_from: null, period_to: null };
    const fromFile = staged(
      { ...holdings, as_of: "2026-10-31", as_of_source: "file" },
      { diff: null },
    );
    expect(importFlow(fromFile).steps[2]).toEqual({ id: "dates", state: "ask", reason: "confirm" });
    const none = staged({ ...holdings, as_of: null }, { diff: null });
    expect(importFlow(none).steps[2]).toEqual({ id: "dates", state: "ask", reason: "set" });
    const stated = staged(
      { ...holdings, as_of: "2026-10-31", as_of_source: "report" },
      { diff: null },
    );
    const flow = importFlow(stated);
    expect(states(stated)).toMatchObject({ dates: "done", preview: "done" });
    expect(flow.canCommit).toBe(true);
  });

  it("never asks rows an assistant prepared for a period, with or without days they cover", () => {
    const none = stagedBatch(addedBatch());
    expect(importFlow(none).steps[2]).toEqual({ id: "dates", state: "done" });
    expect(importFlow(none).current).toBeNull();
    const covers = stagedBatch(addedBatch(), {
      period_from: "2026-01-01",
      period_to: "2026-01-31",
      period_source: "suggested",
    });
    expect(importFlow(covers).steps[2]).toEqual({ id: "dates", state: "done" });
    // The server still decides what blocks saving: an unanswered question does.
    const asking = stagedBatch(addedBatch(), {}, { blockers: ["answer the questions"] });
    expect(importFlow(asking).canCommit).toBe(false);
  });

  it("holds a file with unknown actions", () => {
    const imp = staged(
      {},
      {
        unknown_actions: [{ raw_action: "x", description: null }],
        blockers: ["map the unknown actions"],
      },
    );
    const flow = importFlow(imp);
    expect(flow.held).toBe(true);
    expect(flow.current).toBe("actions");
    expect(flow.canCommit).toBe(false);
  });

  it("needs the removals confirmed when many rows would go", () => {
    const imp = staged({}, { diff: diff({ removed: 8, warning: true }) });
    expect(importFlow(imp).steps.at(-1)).toEqual({ id: "removals", state: "ask" });
    expect(importFlow(imp).canCommit).toBe(false);
    expect(importFlow(imp).needsRemovals).toBe(true);
    expect(importFlow(imp, true).canCommit).toBe(true);
    const waiting = staged({ account_id: null }, { diff: diff({ warning: true }) });
    expect(states(waiting).removals).toBe("wait");
  });

  it("keeps the server's other blockers and refuses to commit", () => {
    const conflict = { code: "covered_by_report", params: { file_name: "a.pdf" }, text: "x" };
    const flow = importFlow(
      staged({}, { conflicts: [conflict], blockers: ["a row lies outside the period"] }),
    );
    expect(flow.conflicts).toEqual([conflict]);
    expect(flow.canCommit).toBe(false);
  });

  it("asks for the period again when the file has rows outside it", () => {
    const params = { first: "2025-12-30", last: "2026-03-01" };
    const conflict = { code: "rows_outside_period", params, text: "x" };
    const left = { ready: false, diff: null, conflicts: [conflict], blockers: ["x"] };
    const imp = staged({ period_source: "user" }, left);
    const flow = importFlow(imp);
    expect(flow.steps[2]).toEqual({ id: "dates", state: "ask", reason: "widen" });
    expect(flow.current).toBe("dates");
    expect(states(imp).preview).toBe("wait");
    expect(flow.canCommit).toBe(false);
    expect(standing(imp)).toBe("ask");
  });

  it("shows a conflict that leaves no diff", () => {
    const conflict = { code: "rows_in_another_account", params: {}, text: "x" };
    const imp = staged({}, { ready: false, diff: null, conflicts: [conflict], blockers: ["x"] });
    expect(states(imp).preview).toBe("done");
    expect(importFlow(imp).canCommit).toBe(false);
    expect(standing(imp)).toBe("blocked");
  });

  it("never commits what isn't staged or has no preview", () => {
    expect(importFlow(staged({ status: "committed" })).canCommit).toBe(false);
    expect(importFlow(staged({ preview: null })).canCommit).toBe(false);
  });
});

describe("what is still needed", () => {
  const note = (code: string, rows?: string) => ({
    code,
    params: rows === undefined ? {} : { rows },
    text: "x",
  });
  const needs = (imp: Import, removals = false) =>
    importFlow(imp, removals).needs.map((n) => (n.kind === "step" ? n.step.id : n.note.code));

  it("is nothing once the file can be saved, or while it has no preview yet", () => {
    expect(needs(staged())).toEqual([]);
    expect(needs(staged({ preview: null }))).toEqual([]);
  });

  it("is the steps that ask, then the conflicts, then the removals, as the card has them", () => {
    const imp = staged(
      {},
      {
        unknown_actions: [{ raw_action: "x", description: null }],
        diff: diff({ removed: 8, warning: true }),
        conflicts: [note("one"), note("two")],
        blockers: ["one", "two", "map the unknown actions"],
      },
    );
    expect(needs(imp)).toEqual(["actions", "one", "two", "removals"]);
    expect(needs(imp, true)).toEqual(["actions", "one", "two"]);
  });

  it("leaves out conflicts that the card doesn't show yet", () => {
    const conflicts = [note("rows_outside_period")];
    const params = { diff: null, conflicts, blockers: ["x"] };
    expect(needs(staged({}, params))).toEqual(["dates"]);
    expect(needs(staged({ account_id: null }, params))).toEqual(["account", "dates"]);
  });

  it("reads the rows a note names", () => {
    expect(namedRows(note("a", "3, 12"))).toEqual([3, 12]);
    expect(namedRows(note("a"))).toEqual([]);
  });
});

describe("startingPeriod", () => {
  const params = { first: "2025-01-02", last: "2025-01-31" };
  const conflict = { code: "rows_outside_period", params, text: "x" };
  const start = (period_from: string, period_to: string, conflicts = [conflict]) =>
    startingPeriod(staged({ period_from, period_to }, { conflicts }));

  it("keeps the period when the rows fit it", () => {
    expect(start("2025-01-01", "2025-03-31", [])).toEqual({ from: "2025-01-01", to: "2025-03-31" });
  });

  it("widens the side that is too short, and keeps the other", () => {
    expect(start("2024-12-01", "2025-01-10")).toEqual({ from: "2024-12-01", to: "2025-01-31" });
    expect(start("2025-01-10", "2025-02-28")).toEqual({ from: "2025-01-02", to: "2025-02-28" });
    expect(start("2025-01-10", "2025-01-20")).toEqual({ from: "2025-01-02", to: "2025-01-31" });
  });

  it("never covers the time between the rows and a period apart from them", () => {
    const rows = { from: "2025-01-02", to: "2025-01-31" };
    expect(start("2024-01-01", "2024-01-31")).toEqual(rows);
    expect(start("2026-01-01", "2026-01-31")).toEqual(rows);
  });
});

describe("standing", () => {
  it("says how a file stands in one word", () => {
    expect(standing(staged())).toBe("ready");
    const not = { ready: false };
    expect(standing(staged({ period_source: "suggested" }, not))).toBe("ask");
    expect(standing(staged({}, { ...not, blockers: ["covered"] }))).toBe("blocked");
    expect(standing(staged({}, { ...not, diff: diff({ removed: 1 }) }))).toBe("replaces");
    const many = staged({}, { ...not, diff: diff({ removed: 9, warning: true }) });
    expect(standing(many)).toBe("replaces");
  });
});

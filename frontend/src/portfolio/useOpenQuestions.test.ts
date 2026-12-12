import { describe, expect, it } from "vitest";

import { fromServer, totalAttention, totalOpen } from "./useOpenQuestions";

describe("open counts", () => {
  it("takes the server's counts and adds them up for the badge", () => {
    const counts = fromServer({ questions: 6, held_files: 3, stale: 1 });
    expect(counts).toEqual({ questions: 6, heldFiles: 3, stale: 1 });
    expect(totalOpen(counts)).toBe(9);
    // Data's badge adds the overdue accounts that aren't held for an answer.
    expect(totalAttention(counts)).toBe(10);
  });
});

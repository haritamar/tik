import { execFile } from "node:child_process";
import { readFileSync } from "node:fs";
import { promisify } from "node:util";

// CI runs the end-to-end tests in parts, side by side (#546): ci.yml's own arguments, given to the
// real Playwright, which only lists the tests (no server and no browser starts).
// backend/tests/test_ci_parts.py checks the rest of the job.

const run = promisify(execFile);

/** The tests Playwright would run with these arguments, each with its project, file and line. */
async function listed(args: string[]): Promise<string[]> {
  const { stdout } = await run(
    process.execPath,
    ["node_modules/@playwright/test/cli.js", "test", "--list", "--reporter=list", ...args],
    { maxBuffer: 16 * 1024 * 1024 },
  );
  const tests = stdout.split("\n").filter((line) => line.startsWith("  ["));
  // Its own count, so that a line read wrongly can't pass for a test left out.
  expect(stdout).toContain(`Total: ${String(tests.length)} tests in `);
  return tests;
}

/** What each part of the `e2e` job gives `playwright test`, as GitHub fills it in. */
function partsInCi(): string[][] {
  const workflow = readFileSync("../.github/workflows/ci.yml", "utf8");
  const job = /\n {2}e2e:\n(.*?)\n {2}\S/s.exec(workflow)?.[1] ?? "";
  const parts = (/matrix: \{ part: \[([\d, ]+)\] \}/.exec(job)?.[1] ?? "").split(", ");
  const given = /npx playwright test (.+)/.exec(job)?.[1] ?? "";
  return parts.map((part) => {
    const filled = given
      .replaceAll("${{ matrix.part }}", part)
      .replaceAll("${{ strategy.job-total }}", String(parts.length));
    expect(filled).not.toContain("${{");
    return filled.split(" ");
  });
}

test("the parts of CI's e2e job hold every end-to-end test once", async () => {
  const inCi = partsInCi();
  expect(inCi.length).toBeGreaterThan(1);
  // First alone: it fills Playwright's cache of compiled specs. Runs that fill an empty one (as on
  // CI's runners) at once can give a test the line it has in the compiled file.
  const every = await listed([]);
  const parts = await Promise.all(inCi.map(listed));
  expect(every.length).toBeGreaterThan(0);
  for (const part of parts) expect(part.length).toBeGreaterThan(0);
  expect(parts.flat().sort()).toEqual(every.sort());
}, 60_000);

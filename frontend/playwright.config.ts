import { defineConfig, devices } from "@playwright/test";

import { PORTS } from "./ports";

const PORT = PORTS.e2e;
/** A second server with its own data directory, for tests that import files. */
const IMPORT_PORT = PORTS.import;
/** A third server with a synthetic portfolio imported through the CLI (e2e/seed.py). */
const SEEDED_PORT = PORTS.seeded;
/**
 * A fourth, fresh server for answering questions: an account number belongs to one portfolio,
 * so the Otsar file the Data page's test answers about can't share the import server.
 */
const ANSWERS_PORT = PORTS.answers;
/** A fifth server with the demo portfolio and no other, for demo.spec.ts, which only reads. */
const DEMO_PORT = PORTS.demo;

export default defineConfig({
  testDir: "e2e",
  fullyParallel: true,
  // PW_WORKERS caps Playwright's workers on a busy machine; unset = its default.
  ...(process.env.PW_WORKERS ? { workers: Number(process.env.PW_WORKERS) } : {}),
  forbidOnly: !!process.env.CI,
  retries: process.env.CI ? 1 : 0,
  reporter: process.env.CI ? [["github"], ["list"], ["html", { open: "never" }]] : "list",
  use: {
    baseURL: `http://127.0.0.1:${String(PORT)}`,
    trace: "retain-on-failure",
  },
  projects: [
    {
      name: "he-light",
      use: { ...devices["Desktop Chrome"], locale: "he-IL", colorScheme: "light" },
    },
    {
      name: "he-dark",
      use: { ...devices["Desktop Chrome"], locale: "he-IL", colorScheme: "dark" },
    },
    {
      name: "en-light",
      use: { ...devices["Desktop Chrome"], locale: "en-US", colorScheme: "light" },
    },
    {
      name: "en-dark",
      use: { ...devices["Desktop Chrome"], locale: "en-US", colorScheme: "dark" },
    },
  ],
  webServer: [
    {
      // Serves the prebuilt frontend; run `npm run build` first. Temp data dir keeps real data out.
      command: `uv run --project ../backend tik serve --no-open --port ${String(PORT)} --dist dist`,
      env: {
        TIK_DATA_DIR: "test-results/e2e-data",
        TIK_AUTO_REFRESH: "0",
        TIK_ADDRESS_LOOKUP: "0",
      },
      url: `http://127.0.0.1:${String(PORT)}/api/health`,
      reuseExistingServer: false,
    },
    {
      // Imports write to the database, so they get their own, fresh each run: the other
      // tests expect no portfolio, and action mappings are shared by every portfolio.
      command: `rm -rf test-results/e2e-import-data && uv run --project ../backend tik serve --no-open --port ${String(IMPORT_PORT)} --dist dist`,
      env: {
        TIK_DATA_DIR: "test-results/e2e-import-data",
        TIK_AUTO_REFRESH: "0",
        TIK_ADDRESS_LOOKUP: "0",
      },
      url: `http://127.0.0.1:${String(IMPORT_PORT)}/api/health`,
      reuseExistingServer: false,
    },
    {
      command: `rm -rf test-results/e2e-answers-data && uv run --project ../backend tik serve --no-open --port ${String(ANSWERS_PORT)} --dist dist`,
      env: {
        TIK_DATA_DIR: "test-results/e2e-answers-data",
        TIK_AUTO_REFRESH: "0",
        TIK_ADDRESS_LOOKUP: "0",
      },
      url: `http://127.0.0.1:${String(ANSWERS_PORT)}/api/health`,
      reuseExistingServer: false,
    },
    {
      command:
        "uv run --project ../backend python e2e/seed.py test-results/e2e-seeded && " +
        `uv run --project ../backend tik serve --no-open --port ${String(SEEDED_PORT)} --dist dist`,
      env: {
        TIK_DATA_DIR: "test-results/e2e-seeded",
        TIK_AUTO_REFRESH: "0",
        TIK_ADDRESS_LOOKUP: "0",
      },
      url: `http://127.0.0.1:${String(SEEDED_PORT)}/api/health`,
      reuseExistingServer: false,
      timeout: 120_000,
    },
    {
      // With no stored prices the demo is built at its stand-in ones: no network.
      command:
        "rm -rf test-results/e2e-demo && uv run --project ../backend tik demo build && " +
        `uv run --project ../backend tik serve --no-open --port ${String(DEMO_PORT)} --dist dist`,
      env: {
        TIK_DATA_DIR: "test-results/e2e-demo",
        TIK_AUTO_REFRESH: "0",
        TIK_ADDRESS_LOOKUP: "0",
      },
      url: `http://127.0.0.1:${String(DEMO_PORT)}/api/health`,
      reuseExistingServer: false,
      timeout: 180_000,
    },
  ],
});

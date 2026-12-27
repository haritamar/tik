import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import { pendingKey } from "../../api/keys";
import { type PendingImports, pollDelay } from "../../api/pendingImports";
import type { components } from "../../api/schema";
import { createQueryClient, Providers } from "../../app/Providers";
import en from "../../i18n/en.json";
import he from "../../i18n/he.json";
import { useOpenQuestions } from "../../portfolio/useOpenQuestions";
import { setTapped, setTappedFile } from "../../push/tapped";
import { media } from "../../setupTests";
import { PortfolioSwitcher } from "../../shell/controls";
import type {
  Answered,
  Arrival,
  CashPair,
  ClosedQuestion,
  Import,
  Job,
  MissingData,
  Pair,
  PriceFile,
  PriceGap,
  Proposal,
  Quiet,
  QuietPeriod,
  RebuildNote,
  SavedPriceFile,
  SplitAnswer,
  SplitQuestion,
  TrackFile,
  TrackLink,
  Unmatched,
} from "./dataApi";
import { DataPage } from "./DataPage";
import { account, alike, diff, health, staged } from "./testFixtures";

// The Data page against a stubbed API (in English, so the strings read as the locale file).

type SecurityOut = components["schemas"]["SecurityOut"];
const s = en.data;

interface State {
  portfolios: { id: number; name: string; locale: "he" | "en"; role: "manage" | "view" }[];
  accounts: ReturnType<typeof account>[];
  health: ReturnType<typeof health>[];
  quiet: Quiet[];
  pairs: Pair[];
  cashPairs: CashPair[];
  arrivals: Arrival[];
  unmatched: Unmatched[];
  answered: Answered[];
  confirmedQuiet: QuietPeriod[];
  splits: SplitQuestion[];
  splitAnswers: SplitAnswer[];
  tracks: TrackLink[];
  closed: ClosedQuestion[];
  sameFunds: components["schemas"]["SameFundOut"][];
  kinds: components["schemas"]["KindQuestionOut"][];
  securities: SecurityOut[];
  priceGaps: PriceGap[];
  savedPriceFiles: SavedPriceFile[];
  missing: MissingData[];
  rebuildNotes: RebuildNote[];
  proposals: Proposal[];
  imports: Import[];
  /** The portfolio's latest run of approved files, as `GET /imports/pending` shows it. */
  run: PendingImports["run"];
  fetchSources: { source: "kraken" | "ibkr"; connectable: boolean; account_id: number | null }[];
  /** Answers for writes, by "METHOD path": a status and body, or a function of the request. */
  writes: Record<string, (body: unknown) => [number, unknown]>;
}

let state: State;
const calls: { method: string; path: string; body: unknown; headers?: Headers }[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(status === 204 ? null : JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function security(id: number, name: string): SecurityOut {
  return {
    id,
    name,
    display_names: { he: name, en: name },
    tase_number: null,
    isin: null,
    symbol: null,
    kind: "etf",
    currency: "ILS",
    currency_source: "report",
    price_unit: "agorot",
    ticker: null,
    ticker_origin: null,
    no_ticker: false,
    unit_changed: false,
    last_price_date: null,
    last_price_sources: [],
    last_price: null,
    last_price_unit: null,
    last_price_currency: null,
    abroad_prices: null,
    checked: [],
    overruled_currencies: [],
  };
}

/** Holds the answer to an upload until released, to see the page while it reads the file. */
let hold: Promise<void> | null = null;

/** What the server counts for the badge, from the lists this state serves (as count_open does). */
function openCounts(st: State) {
  const outs = new Set(
    [...st.pairs, ...st.cashPairs, ...st.arrivals, ...st.unmatched].map((t) => t.out_id),
  );
  return {
    questions:
      st.quiet.length +
      st.splits.length +
      outs.size +
      st.tracks.filter((t) => t.open).length +
      st.closed.filter((c) => c.open).length +
      st.sameFunds.length +
      st.kinds.filter((k) => k.answer === null).length,
    held_files: st.health.reduce((n, a) => n + a.held_imports, 0),
    stale: st.health.filter((a) => a.stale && a.held_imports === 0).length,
  };
}

function serve() {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const url = new URL(request.url);
      const path = url.pathname;
      const method = request.method;
      let body: unknown = null;
      if (method !== "GET" && method !== "DELETE") {
        const type = request.headers.get("Content-Type") ?? "";
        // A request with no body at all (starting a job) has no content type.
        if (type.includes("octet-stream")) body = await request.blob();
        else if (type)
          body = type.includes("json") ? await request.json() : await request.formData();
      }
      calls.push({ method, path, body, headers: request.headers });
      const write = state.writes[`${method} ${path}`];
      if (hold && path === "/api/imports" && method === "POST") await hold;
      if (write) {
        const [status, out] = write(body);
        return json(out, status);
      }
      if (method !== "GET") return json({ code: "not_found", message: "", details: {} }, 404);
      const importMatch = /^\/api\/imports\/(\d+)$/.exec(path);
      if (importMatch) {
        const imp = state.imports.find((i) => i.id === Number(importMatch[1]));
        return imp ? json(imp) : json({ code: "import_not_found" }, 404);
      }
      const routes: Record<string, unknown> = {
        "/api/health/open-counts": openCounts(state),
        "/api/portfolios": state.portfolios,
        "/api/accounts": state.accounts,
        "/api/health/accounts": state.health,
        "/api/health/quiet": state.quiet,
        "/api/health/transfers": {
          pairs: state.pairs,
          cash_pairs: state.cashPairs,
          arrivals: state.arrivals,
          unmatched: state.unmatched,
          answered: state.answered,
        },
        "/api/health/quiet/confirmed": state.confirmedQuiet,
        "/api/health/splits": { questions: state.splits, answered: state.splitAnswers },
        "/api/health/tracks": state.tracks,
        "/api/health/closed": state.closed,
        "/api/health/same-funds": state.sameFunds,
        "/api/health/kinds": state.kinds,
        "/api/proposals": state.proposals,
        "/api/securities": state.securities,
        "/api/securities/41/fund": {
          security_id: 41,
          kind: "mutual_fund",
          day: "2026-11-28",
          fee: null,
          equity: null,
          fx: null,
          bonds: null,
          manual: null,
        },
        "/api/health/prices": state.priceGaps,
        "/api/imports/prices": state.savedPriceFiles,
        "/api/health/missing": state.missing,
        "/api/health/rebuild": state.rebuildNotes,
        "/api/imports/fetch/sources": state.fetchSources,
        "/api/imports/pending": pendingOf(state.imports, state.run),
      };
      return path in routes ? json(routes[path]) : json({ code: "not_found" }, 404);
    }),
  );
}

const LISTED = new Set(["queued", "processing", "failed", "staged"]);

/** What `GET /imports/pending` answers: the unfinished files with their previews, and the counts. */
function pendingOf(imports: Import[], run: PendingImports["run"] = null) {
  const listed = imports.filter((i) => LISTED.has(i.status));
  const staged = listed.filter((i) => i.status === "staged" && !i.in_run);
  const count = (status: string) => listed.filter((i) => i.status === status).length;
  return {
    imports: listed,
    counts: {
      queued: count("queued"),
      processing: count("processing"),
      ready: staged.filter((i) => i.preview?.ready && !i.preview_outdated).length,
      needs_answer: staged.filter((i) => !i.preview?.ready && !i.preview_outdated).length,
      updating: staged.filter((i) => i.preview_outdated).length,
      failed: count("failed"),
      saving: listed.filter((i) => i.in_run).length,
    },
    run,
  };
}

function renderPage(language: "en" | "he" = "en", extra?: ReactNode) {
  window.localStorage.setItem("tik-language", language);
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  render(
    <Providers queryClient={client} env="test">
      <PortfolioSwitcher />
      <DataPage />
      {extra}
    </Providers>,
  );
  return client;
}

const MANAGER = [{ id: 1, name: "Mine", locale: "en" as const, role: "manage" as const }];

beforeEach(() => {
  hold = null;
  calls.length = 0;
  state = {
    portfolios: MANAGER,
    accounts: [],
    health: [],
    quiet: [],
    pairs: [],
    cashPairs: [],
    arrivals: [],
    unmatched: [],
    answered: [],
    confirmedQuiet: [],
    splits: [],
    splitAnswers: [],
    tracks: [],
    closed: [],
    sameFunds: [],
    kinds: [],
    securities: [],
    priceGaps: [],
    savedPriceFiles: [],
    missing: [],
    rebuildNotes: [],
    proposals: [],
    imports: [],
    run: null,
    fetchSources: [],
    writes: {},
  };
  serve();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
});

function writes(method: string) {
  return calls.filter((c) => c.method === method);
}

describe("the Data page", () => {
  it("offers to start a portfolio when there is none", async () => {
    state.portfolios = [];
    state.writes["POST /api/portfolios"] = () => [201, { id: 3, name: "Ours", locale: "en" }];
    renderPage();
    const name = await screen.findByLabelText(s.newPortfolio.name);
    fireEvent.change(name, { target: { value: " Ours " } });
    fireEvent.click(screen.getByRole("button", { name: s.newPortfolio.create }));
    await waitFor(() => {
      expect(writes("POST")[0]?.body).toEqual({ name: "Ours", locale: "en" });
    });
  });

  it("shows an error when the portfolios can't load, and says when there's nothing yet", async () => {
    state.portfolios = "fail" as unknown as State["portfolios"];
    state.writes["GET /api/portfolios"] = () => [500, { code: "internal_error" }];
    renderPage();
    expect(await screen.findByText(en.errors.load)).toBeInTheDocument();
  });

  it("with no data: no questions, the dropzone, and how to start", async () => {
    renderPage();
    expect(await screen.findByText(s.questions.none)).toBeInTheDocument();
    expect(await screen.findByText(s.questions.noneOpen)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: s.add.pick })).toBeInTheDocument();
    expect(await screen.findByText(s.freshness.empty)).toBeInTheDocument();
  });

  it("says on an account's row that its value is estimated from its track", async () => {
    state.accounts = [account(2, { display_name: "Pension" })];
    state.health = [
      health(2, {
        estimate: {
          account_id: 2,
          after: "2025-12-31",
          start: "2026-01-01",
          to: "2026-10-31",
          track_id: 71,
          track_name: "Alpha Growth",
        },
      }),
    ];
    renderPage();
    expect(
      await screen.findByText(/Estimated to 10\/2026 from .*Alpha Growth/),
    ).toBeInTheDocument();
  });

  it("says when the questions or the accounts can't load", async () => {
    state.writes["GET /api/health/quiet"] = () => [500, { code: "internal_error" }];
    state.writes["GET /api/health/accounts"] = () => [500, { code: "internal_error" }];
    renderPage();
    expect(await screen.findByText(s.questions.loadError)).toBeInTheDocument();
    expect(await screen.findByText(s.freshness.loadError)).toBeInTheDocument();
  });

  it("uploads each file on its own and lists what failed", async () => {
    state.writes["POST /api/imports"] = (body) => {
      const file = (body as FormData).get("files") as File;
      if (file.name === "bad.csv")
        return [
          201,
          [{ file_name: "bad.csv", staged: null, error: { code: "unrecognized_file" } }],
        ];
      const imp = staged({ id: 5, file_name: "good.xlsx" });
      state.imports = [imp];
      return [201, [{ file_name: "good.xlsx", staged: imp, error: null }]];
    };
    state.accounts = [account(7, { display_name: "Broker" })];
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    const good = new File(["x"], "good.xlsx", { lastModified: 1_700_000_000_000 });
    const bad = new File(["yy"], "bad.csv");
    fireEvent.change(input, { target: { files: [good, bad] } });
    expect(
      await screen.findByText(s.upload.unrecognized_file, { exact: false }),
    ).toBeInTheDocument();
    const posts = writes("POST");
    expect(posts).toHaveLength(2);
    const form = posts[0]?.body as FormData;
    const sent = form.get("files") as File;
    expect(sent.name).toBe("good.xlsx");
    expect(await sent.text()).toBe("x");
    expect(form.get("modified")).toBe("1700000000000");
    expect(await screen.findByRole("article", { name: "good.xlsx" })).toBeInTheDocument();
  });

  describe("a file tik can't read", () => {
    const upload = () => {
      renderPage();
      return screen.findByLabelText(s.add.pick).then((input) => {
        fireEvent.change(input, { target: { files: [new File(["yy"], "bad.csv")] } });
      });
    };
    const failed = (details: Record<string, unknown>) => {
      state.writes["POST /api/imports"] = () => [
        201,
        [{ file_name: "bad.csv", staged: null, error: { code: "unrecognized_file", details } }],
      ];
    };

    it("asks once whether to keep a file held for a limited time; unchecking deletes it", async () => {
      failed({ error_id: 7, kept_days: 30 });
      state.writes["DELETE /api/errors/7/file"] = () => [204, null];
      await upload();
      const box = await screen.findByRole("checkbox", { name: /30/ });
      expect(box).toBeChecked();
      fireEvent.click(box);
      expect(await screen.findByText(s.upload.keepFileDeclined)).toBeInTheDocument();
      expect(writes("DELETE")).toHaveLength(1);
      expect(screen.getByRole("checkbox", { name: /30/ })).not.toBeChecked();
    });

    it("shows no question when the file is kept for good (nothing hosted)", async () => {
      failed({});
      await upload();
      await screen.findByText(s.upload.unrecognized_file, { exact: false });
      expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
    });
  });

  describe("a file above the server's direct cap (hosted)", () => {
    const me = { id: 1, direct_upload_max_bytes: 3 };
    const target = {
      object: "staging/1/abc",
      url: "https://storage.example/bucket/staging/1/abc?sig",
      content_type: "application/octet-stream",
      headers: { "x-goog-content-length-range": "0,104857600" },
      expires_in_seconds: 900,
    };

    it("sends it through a signed URL, and the small ones in the request as before", async () => {
      state.writes["GET /api/me"] = () => [200, me];
      state.writes["POST /api/imports/upload-url"] = () => [200, target];
      state.writes["PUT /bucket/staging/1/abc"] = () => [200, {}];
      state.writes["POST /api/imports/from-staging"] = () => {
        const imp = staged({ id: 6, file_name: "big.xlsx" });
        state.imports = [imp];
        return [201, { file_name: "big.xlsx", staged: imp, error: null }];
      };
      state.writes["POST /api/imports"] = () => [
        201,
        [{ file_name: "small.csv", staged: null, error: { code: "unrecognized_file" } }],
      ];
      state.accounts = [account(7, { display_name: "Broker" })];
      renderPage();
      const input = await screen.findByLabelText(s.add.pick);
      await waitFor(() => {
        expect(calls.some((c) => c.path === "/api/me")).toBe(true);
      });
      const big = new File(["xxxx"], "big.xlsx", { lastModified: 1_700_000_000_000 });
      const small = new File(["x"], "small.csv");
      fireEvent.change(input, { target: { files: [big, small] } });
      expect(await screen.findByRole("article", { name: "big.xlsx" })).toBeInTheDocument();
      expect(
        await screen.findByText(s.upload.unrecognized_file, { exact: false }),
      ).toBeInTheDocument();
      const sent = calls.filter((c) => c.method !== "GET").map((c) => `${c.method} ${c.path}`);
      expect(sent).toEqual([
        "POST /api/imports/upload-url",
        "PUT /bucket/staging/1/abc",
        "POST /api/imports/from-staging",
        "POST /api/imports",
      ]);
      const put = calls.find((c) => c.method === "PUT");
      expect(put?.headers?.get("x-goog-content-length-range")).toBe("0,104857600");
      const asked = calls.find((c) => c.path === "/api/imports/upload-url")?.body;
      expect(asked).toEqual({ file_name: "big.xlsx", size: 4 });
      const fromStaging = calls.find((c) => c.path === "/api/imports/from-staging")?.body;
      expect(fromStaging).toEqual({
        object: "staging/1/abc",
        file_name: "big.xlsx",
        modified: 1_700_000_000_000,
      });
    });

    it("shows a failed PUT as that file's own error row", async () => {
      state.writes["GET /api/me"] = () => [200, me];
      state.writes["POST /api/imports/upload-url"] = () => [200, target];
      state.writes["PUT /bucket/staging/1/abc"] = () => [403, {}];
      renderPage();
      const input = await screen.findByLabelText(s.add.pick);
      await waitFor(() => {
        expect(calls.some((c) => c.path === "/api/me")).toBe(true);
      });
      fireEvent.change(input, { target: { files: [new File(["xxxx"], "big.xlsx")] } });
      expect(await screen.findByText(s.upload.upload_failed, { exact: false })).toBeVisible();
      expect(calls.some((c) => c.path === "/api/imports/from-staging")).toBe(false);
    });

    it("shows the server's refusal of the size as that file's error", async () => {
      state.writes["GET /api/me"] = () => [200, me];
      state.writes["POST /api/imports/upload-url"] = () => [
        413,
        { code: "track_file_too_large", message: "x", details: {} },
      ];
      renderPage();
      const input = await screen.findByLabelText(s.add.pick);
      await waitFor(() => {
        expect(calls.some((c) => c.path === "/api/me")).toBe(true);
      });
      fireEvent.change(input, { target: { files: [new File(["xxxx"], "big.csv")] } });
      expect(
        await screen.findByText(s.upload.track_file_too_large, { exact: false }),
      ).toBeVisible();
    });
  });

  it("takes files dropped on the dropzone, and says when the upload itself fails", async () => {
    state.writes["POST /api/imports"] = () => [403, { code: "forbidden" }];
    renderPage();
    const zone = await screen.findByTestId("dropzone");
    fireEvent.dragOver(zone);
    fireEvent.dragLeave(zone);
    fireEvent.drop(zone, { dataTransfer: { files: [new File(["x"], "a.xlsx")] } });
    expect(await screen.findByText(s.errors.forbidden)).toBeInTheDocument();
  });

  it("commits a settled file and says what it saved", async () => {
    state.accounts = [account(7, { display_name: "Broker" })];
    state.imports = [staged({ id: 5 })];
    state.writes["POST /api/imports/5/commit"] = () => {
      state.imports = [];
      return [200, staged({ id: 5, status: "committed" })];
    };
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    expect(within(card).getByText("01/01/2026–31/03/2026")).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: s.import.confirm }));
    expect(
      await screen.findByText("Saved report.xlsx. Broker is covered to 31/03/2026."),
    ).toBeInTheDocument();
    expect(writes("POST")[0]?.body).toMatchObject({ confirm_removals: false, seen: "seen" });
  });

  describe("a file that an assistant's link names", () => {
    const names = (n: number) =>
      Array.from({ length: n }, (_, i) =>
        staged({ id: 5 + i, file_name: `f${String(5 + i)}.xls` }),
      );
    const kept = () => window.sessionStorage.getItem("tik-tapped-file");

    afterEach(() => {
      setTapped(null);
      setTappedFile(null);
    });

    it("is gone to and opened in a long list, in its portfolio", async () => {
      const scrolled = vi.fn();
      Element.prototype.scrollIntoView = scrolled;
      state.portfolios = [...MANAGER, { id: 2, name: "Other", locale: "en", role: "manage" }];
      state.imports = names(5);
      // The file is the other portfolio's only.
      const answer = globalThis.fetch as (request: Request) => Promise<Response>;
      vi.stubGlobal("fetch", (request: Request) =>
        request.url.endsWith("/api/imports/pending") &&
        request.headers.get("X-Tik-Portfolio") !== "2"
          ? Promise.resolve(json(pendingOf([])))
          : answer(request),
      );
      setTapped(2);
      setTappedFile(7);
      renderPage();
      const card = await screen.findByRole("article", { name: "f7.xls" });
      await waitFor(() => {
        expect(card).toHaveFocus();
      });
      expect(scrolled).toHaveBeenCalledWith({ block: "start" });
      expect(within(card).getByRole("button", { name: s.import.confirm })).toBeInTheDocument();
      expect(kept()).toBeNull();
      expect(window.localStorage.getItem("tik-portfolio")).toBe("2");
    });

    it("is found when it is newer than the list on the page", async () => {
      Element.prototype.scrollIntoView = vi.fn();
      state.imports = names(1);
      renderPage();
      await screen.findByRole("article", { name: "f5.xls" });
      state.imports = names(2);
      act(() => {
        setTappedFile(6);
      });
      const card = await screen.findByRole("article", { name: "f6.xls" });
      await waitFor(() => {
        expect(card).toHaveFocus();
      });
    });

    it("is dropped when it doesn't wait any more", async () => {
      state.imports = names(1);
      setTappedFile(99);
      renderPage();
      await waitFor(() => {
        expect(kept()).toBeNull();
      });
      expect(await screen.findByRole("article", { name: "f5.xls" })).not.toHaveFocus();
    });
  });

  describe("approving the ready files together", () => {
    const statement = (id: number, as_of: string, over: Parameters<typeof staged>[1] = {}) =>
      staged(
        {
          id,
          file_name: `s${String(id)}.xls`,
          report_kind: "holdings",
          as_of,
          as_of_source: "report",
          period_from: null,
          period_to: null,
          period_source: null,
        },
        { diff: null, holdings_new: 4, ...over },
      );
    const approveCalls = () => writes("POST").filter((c) => c.path === "/api/imports/approve");
    const run = (over: Partial<NonNullable<PendingImports["run"]>> = {}) => ({
      id: 1,
      count: 3,
      saved: 0,
      not_saved: [],
      finished: false,
      created_at: new Date().toISOString(),
      finished_at: null,
      ...over,
    });
    const inRun = (imp: Import): Import => ({ ...imp, in_run: true });
    const approveName = (count: number) =>
      s.add.approveReady_other.replace("{{count}}", String(count));

    it("isn't offered for one ready file", async () => {
      state.imports = [
        statement(1, "2026-01-31"),
        statement(2, "2026-02-28", { ready: false, holdings_replaced: 4 }),
      ];
      renderPage();
      await screen.findByRole("article", { name: "s2.xls" });
      expect(screen.queryByRole("button", { name: /Approve the/ })).toBeNull();
    });

    it("sends one request with the ready files and what each preview said", async () => {
      state.accounts = [account(7, { display_name: "Bank" })];
      const withToken = (imp: Import, token: string): Import => ({
        ...imp,
        preview: imp.preview && { ...imp.preview, token },
      });
      state.imports = [
        withToken(statement(5, "2026-02-28"), "t5"),
        withToken(statement(4, "2026-01-31"), "t4"),
        withToken(staged({ id: 3, file_name: "rows.xls" }), "t3"),
        // Its preview is being recomputed: not approved on the strength of the old one.
        { ...withToken(statement(6, "2026-03-31"), "t6"), preview_outdated: true },
        staged({ id: 2, file_name: "asks.xls", period_source: "suggested" }, { ready: false }),
        staged({ id: 1, file_name: "gone.xls" }, { ready: false, diff: diff({ removed: 1 }) }),
      ];
      state.writes["POST /api/imports/approve"] = () => {
        state.imports = state.imports.map((i) => (i.preview?.ready ? inRun(i) : i));
        state.run = run({ count: 3 });
        return [201, state.run];
      };
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: approveName(3) }));
      expect(await screen.findByText("Saving file 1 of 3…")).toBeInTheDocument();
      // One request, not one per file, and no order of the page's own.
      expect(writes("POST")).toHaveLength(1);
      const sent = (approveCalls()[0]?.body as { files: { id: number; seen: string }[] }).files;
      expect(sent.map((f) => f.seen).sort()).toEqual(["t3", "t4", "t5"]);
      expect(sent.map((f) => f.id).sort()).toEqual([3, 4, 5]);
      expect(screen.queryByRole("button", { name: approveName(3) })).toBeNull();
    });

    it("shows a run in progress from the list, and its files can't be changed", async () => {
      state.imports = [
        inRun(statement(1, "2026-01-31")),
        inRun(statement(2, "2026-02-28")),
        statement(3, "2026-03-31", { ready: false, holdings_replaced: 4 }),
      ];
      state.run = run({ count: 2, saved: 1 });
      renderPage();
      // 1 saved of 2: the second is being saved.
      expect(await screen.findByText("Saving file 2 of 2…")).toBeInTheDocument();
      expect(screen.getByText(s.add.approvingNote)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Approve the/ })).toBeNull();
      const card = screen.getByRole("article", { name: "s2.xls" });
      expect(within(card).getByRole("button", { name: s.import.confirm })).toBeDisabled();
      expect(within(card).getByRole("button", { name: s.import.cancel })).toBeDisabled();
      expect(within(card).getAllByText(s.import.line.saving).length).toBeGreaterThan(0);
      // A file outside the run is not held back.
      const other = screen.getByRole("article", { name: "s3.xls" });
      expect(within(other).queryByText(s.import.line.saving)).toBeNull();
    });

    it("polls while the run saves, reads the rest again as it goes, and stops after", async () => {
      state.accounts = [account(7, { display_name: "Bank" })];
      // A file outside the run keeps a card (and so the accounts) on the page.
      const other = statement(3, "2026-03-31", { ready: false });
      state.imports = [inRun(statement(1, "2026-01-31")), inRun(statement(2, "2026-02-28")), other];
      state.run = run({ count: 2 });
      renderPage();
      await screen.findByText("Saving file 1 of 2…");
      const polls = () => calls.filter((c) => c.path === "/api/imports/pending").length;
      const accountReads = () => calls.filter((c) => c.path === "/api/accounts").length;
      const before = accountReads();
      // The worker saved the first.
      state.imports = [
        { ...statement(1, "2026-01-31"), status: "committed" },
        inRun(statement(2, "2026-02-28")),
        other,
      ];
      state.run = run({ count: 2, saved: 1 });
      expect(await screen.findByText("Saving file 2 of 2…", {}, { timeout: 6000 })).toBeVisible();
      // A file saved mid-run doesn't read everything else again.
      expect(accountReads()).toBe(before);
      // And the second: the run is over, the result is there and the polling stops.
      state.imports = [
        { ...statement(1, "2026-01-31"), status: "committed" },
        { ...statement(2, "2026-02-28"), status: "committed" },
        other,
      ];
      state.run = run({
        count: 2,
        saved: 2,
        finished: true,
        finished_at: new Date().toISOString(),
      });
      expect(await screen.findByText("Saved 2 files.", {}, { timeout: 6000 })).toBeVisible();
      // The run's end does, once.
      await waitFor(() => {
        expect(accountReads()).toBeGreaterThan(before);
      });
      expect(screen.queryByText(/Saving file/)).toBeNull();
      const settled = polls();
      await new Promise((resolve) => setTimeout(resolve, 3500));
      expect(polls()).toBe(settled);
    }, 20_000);

    it("says which files weren't saved and why, after a reload too", async () => {
      state.imports = [
        statement(2, "2026-02-28", { ready: false, holdings_replaced: 4 }),
        statement(3, "2026-03-31", { ready: false }),
        statement(4, "2026-04-30", { ready: false }),
      ];
      state.run = run({
        count: 5,
        saved: 2,
        finished: true,
        finished_at: new Date().toISOString(),
        not_saved: [
          { id: 2, file_name: "s2.xls", code: "would_replace_rows" },
          { id: 3, file_name: "s3.xls", code: "commit_failed" },
          { id: 4, file_name: "s4.xls", code: "not_allowed" },
          // Gone since: no longer named.
          { id: 9, file_name: "gone.xls", code: "import_not_staged" },
        ],
      });
      renderPage();
      expect(await screen.findByText("Saved 2 files.")).toBeInTheDocument();
      expect(screen.getByText(s.add.notApproved_other.replace("{{count}}", "3"))).toBeVisible();
      expect(screen.getByText(s.errors.would_replace_rows, { exact: false })).toHaveTextContent(
        "s2.xls",
      );
      expect(screen.getByText(s.errors.commit_failed, { exact: false })).toHaveTextContent(
        "s3.xls",
      );
      expect(screen.getByText(s.errors.not_allowed, { exact: false })).toHaveTextContent("s4.xls");
      expect(screen.queryByText("gone.xls")).toBeNull();
    });

    it("doesn't show the run before while a new approval is on its way", async () => {
      state.imports = [statement(1, "2026-01-31"), statement(2, "2026-02-28")];
      state.run = run({
        count: 5,
        saved: 5,
        finished: true,
        finished_at: new Date().toISOString(),
      });
      let release = () => {};
      const wait = new Promise<void>((resolve) => {
        release = resolve;
      });
      state.writes["POST /api/imports/approve"] = () => [201, run({ id: 2, count: 2 })];
      const answer = globalThis.fetch;
      vi.stubGlobal("fetch", async (request: Request) => {
        if (request.url.endsWith("/api/imports/approve")) await wait;
        return answer(request);
      });
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: approveName(2) }));
      expect(await screen.findByText(s.add.approvingStart)).toBeInTheDocument();
      expect(screen.queryByText(/of 5/)).toBeNull();
      release();
    });

    it("clears a refused approval once the run that refused it ends", async () => {
      state.imports = [statement(1, "2026-01-31"), statement(2, "2026-02-28")];
      // Another tab's run started just before: the server refuses, and the list shows the run.
      state.writes["POST /api/imports/approve"] = () => {
        state.imports = state.imports.map(inRun);
        state.run = run({ count: 2 });
        return [409, { code: "approve_running" }];
      };
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: approveName(2) }));
      expect(await screen.findByText(s.errors.approve_running)).toBeInTheDocument();
      await screen.findByText(/Saving file/);
      expect(screen.getByText(s.errors.approve_running)).toBeInTheDocument();
      state.imports = state.imports.map((i) => ({ ...i, status: "committed" }));
      state.run = run({
        count: 2,
        saved: 2,
        finished: true,
        finished_at: new Date().toISOString(),
      });
      expect(await screen.findByText("Saved 2 files.", {}, { timeout: 8000 })).toBeVisible();
      expect(screen.queryByText(s.errors.approve_running)).toBeNull();
    }, 20_000);

    it("shows nothing for a run that saved nothing and left nothing waiting", async () => {
      state.imports = [statement(1, "2026-01-31", { ready: false })];
      state.run = run({
        count: 1,
        saved: 0,
        finished: true,
        finished_at: new Date().toISOString(),
        not_saved: [{ id: 9, file_name: "gone.xls", code: "import_not_staged" }],
      });
      renderPage();
      await screen.findByRole("article", { name: "s1.xls" });
      expect(screen.queryByText(/weren't saved|wasn't saved/)).toBeNull();
      expect(screen.queryByText(/^Saved/)).toBeNull();
    });

    it("doesn't show a run that ended long ago", async () => {
      state.imports = [statement(1, "2026-01-31", { ready: false })];
      const longAgo = new Date(Date.now() - 3 * 3600_000).toISOString();
      state.run = run({ count: 2, saved: 2, finished: true, finished_at: longAgo });
      renderPage();
      await screen.findByRole("article", { name: "s1.xls" });
      expect(screen.queryByText("Saved 2 files.")).toBeNull();
    });

    it("says plainly when a run is already going", async () => {
      state.imports = [statement(1, "2026-01-31"), statement(2, "2026-02-28")];
      state.writes["POST /api/imports/approve"] = () => [409, { code: "approve_running" }];
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: approveName(2) }));
      expect(await screen.findByText(s.errors.approve_running)).toBeInTheDocument();
    });

    it("says plainly when a file turned out to be in a run", async () => {
      state.imports = [statement(1, "2026-01-31")];
      state.writes["DELETE /api/imports/1"] = () => [409, { code: "import_in_run" }];
      renderPage();
      const card = await screen.findByRole("article", { name: "s1.xls" });
      fireEvent.click(within(card).getByRole("button", { name: s.import.cancel }));
      fireEvent.click(within(card).getByRole("button", { name: s.import.discard }));
      expect(await within(card).findByText(s.errors.import_in_run)).toBeInTheDocument();
      expect(he.data.errors.import_in_run).toBeTruthy();
    });

    it("waits for an upload that still runs after leaving the page and coming back", async () => {
      state.imports = [statement(1, "2026-01-31"), statement(2, "2026-02-28")];
      state.writes["POST /api/imports"] = () => [201, []];
      let release = () => {};
      hold = new Promise<void>((resolve) => {
        release = resolve;
      });
      const client = renderPage();
      const input = await screen.findByLabelText(s.add.pick);
      fireEvent.change(input, { target: { files: [new File(["x"], "a.xls")] } });
      await waitFor(() => {
        expect(writes("POST")).toHaveLength(1);
      });
      cleanup();
      render(
        <Providers queryClient={client} env="test">
          <DataPage />
        </Providers>,
      );
      expect(await screen.findByRole("button", { name: approveName(2) })).toBeDisabled();
      release();
      await waitFor(() => {
        expect(screen.getByRole("button", { name: approveName(2) })).toBeEnabled();
      });
    });

    it("lists many files as lines that open, the ones that need something first", async () => {
      state.accounts = [account(7, { display_name: "Bank" })];
      state.imports = [
        statement(9, "2026-03-31"),
        statement(8, "2026-02-28", {
          warnings: [{ code: "no_new_rows", params: { through: "2026-02-28" }, text: "x" }],
        }),
        statement(7, "2026-01-31"),
        staged({ id: 6, file_name: "asks.xls", period_source: "suggested" }, { ready: false }),
      ];
      renderPage();
      await screen.findByRole("button", { name: approveName(3) });
      const cards = screen.getAllByRole("article");
      expect(cards.map((c) => c.getAttribute("aria-label"))).toEqual([
        "asks.xls",
        "s9.xls",
        "s8.xls",
        "s7.xls",
      ]);
      const line = screen.getByRole("button", { name: /s8\.xls/ });
      expect(line).toHaveTextContent("Bank · holdings report · 28/02/2026");
      expect(line).toHaveTextContent(s.import.line.ready);
      expect(line).toHaveTextContent(s.import.line.notes_one);
      expect(screen.queryByRole("button", { name: s.import.confirm })).toBeNull();
      fireEvent.click(line);
      expect(line).toHaveAttribute("aria-expanded", "true");
      expect(screen.getByRole("button", { name: s.import.confirm })).toBeEnabled();
      // Safari would focus the card when its line is pressed, opening it before the click does.
      expect(fireEvent.mouseDown(line)).toBe(false);
      // Something that takes the portfolio to a card (a fetch) opens it.
      act(() => {
        screen.getByRole("article", { name: "asks.xls" }).focus();
      });
      expect(screen.getByRole("button", { name: s.import.confirmPeriod })).toBeInTheDocument();
    });
  });

  it("goes on with the other files when one upload gets no answer, and cuts a long list", async () => {
    let n = 0;
    state.writes["POST /api/imports"] = () => {
      n += 1;
      if (n === 1) return [500, { code: "internal_error" }];
      return [
        201,
        [{ file_name: `f${String(n)}.xls`, staged: null, error: { code: "already_imported" } }],
      ];
    };
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    let release = () => {};
    hold = new Promise<void>((resolve) => {
      release = resolve;
    });
    const files = Array.from({ length: 7 }, (_, i) => new File(["x"], `f${String(i + 1)}.xls`));
    fireEvent.change(input, { target: { files } });
    expect(await screen.findByText("Sending file 1 of 7…")).toBeInTheDocument();
    release();
    expect(await screen.findByText(s.upload.internal_error, { exact: false })).toBeInTheDocument();
    expect(n).toBe(7);
    expect(screen.getAllByText(s.upload.already_imported, { exact: false })).toHaveLength(4);
    fireEvent.click(screen.getByRole("button", { name: "Show all (7)" }));
    expect(screen.getAllByText(s.upload.already_imported, { exact: false })).toHaveLength(6);
  });

  it("shows the preview again when what the file does has changed", async () => {
    state.imports = [staged({ id: 5 })];
    state.writes["POST /api/imports/5/commit"] = () => {
      state.imports = [staged({ id: 5 }, { token: "now" })];
      return [409, { code: "preview_changed", message: "", details: {} }];
    };
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    fireEvent.click(within(card).getByRole("button", { name: s.import.confirm }));
    expect(await within(card).findByText(s.errors.preview_changed)).toBeInTheDocument();
    await waitFor(() => {
      fireEvent.click(within(card).getByRole("button", { name: s.import.confirm }));
      expect(writes("POST").at(-1)?.body).toMatchObject({ seen: "now" });
    });
  });

  it("asks before committing many removals, and sends the confirmation", async () => {
    state.imports = [staged({ id: 5 }, { diff: diff({ removed: 4, changed: 1, warning: true }) })];
    state.writes["POST /api/imports/5/commit"] = () => [409, { code: "import_blocked" }];
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    const confirm = within(card).getByRole("button", { name: s.import.confirm });
    expect(confirm).toBeDisabled();
    fireEvent.click(within(card).getByRole("checkbox"));
    fireEvent.click(confirm);
    expect(await within(card).findByText(s.errors.import_blocked)).toBeInTheDocument();
    expect(writes("POST")[0]?.body).toMatchObject({ confirm_removals: true });
  });

  it("asks again about removals when the counts change", async () => {
    state.imports = [staged({ id: 5 }, { diff: diff({ removed: 4, warning: true }) })];
    const client = renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    fireEvent.click(within(card).getByRole("checkbox"));
    expect(within(card).getByRole("button", { name: s.import.confirm })).toBeEnabled();
    act(() => {
      client.setQueryData(
        pendingKey(1),
        pendingOf([staged({ id: 5 }, { diff: diff({ removed: 9, warning: true }) })]),
      );
    });
    await waitFor(() => {
      expect(within(card).getByRole("checkbox")).not.toBeChecked();
    });
    expect(within(card).getByRole("button", { name: s.import.confirm })).toBeDisabled();
  });

  it("forgets the answers shown when switching portfolio", async () => {
    state.portfolios = [...MANAGER, { id: 2, name: "Other", locale: "en", role: "manage" }];
    state.accounts = [account(7, { display_name: "Bank" })];
    state.quiet = [
      { account_id: 7, start: "2026-10-01", end: "2026-10-31", last_trade: null, question: "" },
    ];
    renderPage();
    const card = await screen.findByRole("article", { name: s.quiet.kind });
    fireEvent.click(within(card).getByRole("button", { name: s.quiet.some }));
    expect(within(card).getByText(/Export 01\/10\/2026/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Portfolio shown: Mine" }));
    fireEvent.click(await screen.findByRole("menuitem", { name: "Other" }));
    const other = await screen.findByRole("article", { name: s.quiet.kind });
    expect(within(other).getByRole("button", { name: s.quiet.none })).toBeInTheDocument();
    expect(screen.queryByText(/Export 01\/10\/2026/)).toBeNull();
  });

  it("discards a file only after asking", async () => {
    state.imports = [staged({ id: 5 })];
    state.writes["DELETE /api/imports/5"] = () => {
      state.imports = [];
      return [204, null];
    };
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    fireEvent.click(within(card).getByRole("button", { name: s.import.cancel }));
    expect(within(card).getByText(s.import.discardNote)).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: s.import.keep }));
    fireEvent.click(within(card).getByRole("button", { name: s.import.cancel }));
    fireEvent.click(within(card).getByRole("button", { name: s.import.discard }));
    await waitFor(() => {
      expect(screen.queryByRole("article", { name: "report.xlsx" })).toBeNull();
    });
    expect(writes("DELETE")).toHaveLength(1);
  });

  it("creates a Spark account with its kind", async () => {
    const question = {
      decision: "create" as const,
      suggested_account_id: null,
      candidates: [],
      needs_kind: true,
      may_create: true,
      default_name: "Spark",
    };
    state.imports = [
      staged(
        { id: 5, institution: "spark", account_id: null },
        { account_question: question, diff: null, blockers: ["assign an account"] },
      ),
    ];
    state.writes["PATCH /api/imports/5"] = () => [422, { code: "account_kind_required" }];
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    const create = within(card).getByRole("button", { name: s.import.createAccount });
    expect(create).toBeDisabled();
    fireEvent.change(within(card).getByLabelText(s.import.accountKind), {
      target: { value: "hishtalmut" },
    });
    fireEvent.change(within(card).getByLabelText(s.import.accountName), {
      target: { value: "Study" },
    });
    fireEvent.click(create);
    expect(await within(card).findByText(s.errors.account_kind_required)).toBeInTheDocument();
    expect(writes("PATCH")[0]?.body).toEqual({
      new_account: { display_name: "Study", account_kind: "hishtalmut" },
    });
  });

  it("confirms a suggested account, or picks another", async () => {
    state.accounts = [
      account(7, { display_name: "Gemel A" }),
      account(8, { display_name: "Gemel B" }),
    ];
    const question = {
      decision: "confirm" as const,
      suggested_account_id: 7,
      candidates: [
        { account_id: 7, label: "a", score: 0.9 },
        { account_id: 8, label: "b", score: null },
      ],
      needs_kind: false,
      may_create: true,
      default_name: "Spark",
    };
    state.imports = [
      staged({ id: 5, account_id: null }, { account_question: question, diff: null }),
    ];
    state.writes["PATCH /api/imports/5"] = (body) => {
      const id = (body as { account_id: number }).account_id;
      state.imports = [staged({ id: 5, account_id: id })];
      return [200, state.imports[0]];
    };
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    expect(await within(card).findByText("Is this file from Gemel A?")).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: s.import.anotherAccount }));
    fireEvent.change(within(card).getByLabelText(s.import.whichAccount), {
      target: { value: "8" },
    });
    fireEvent.click(within(card).getByRole("button", { name: s.import.useAccount }));
    expect(await within(card).findByText("Gemel B")).toBeInTheDocument();
    expect(writes("PATCH")[0]?.body).toEqual({ account_id: 8 });
  });

  it("switches from choosing to a new account, and confirms a suggestion with yes", async () => {
    const choose = {
      decision: "choose" as const,
      suggested_account_id: null,
      candidates: [{ account_id: 7, label: "Seven (spark)", score: null }],
      needs_kind: false,
      may_create: true,
      default_name: "Spark",
    };
    state.imports = [
      staged({ id: 5, account_id: null }, { account_question: choose, diff: null }),
      staged(
        { id: 6, file_name: "other.xlsx", account_id: null },
        {
          account_question: { ...choose, decision: "confirm", suggested_account_id: 7 },
          diff: null,
        },
      ),
    ];
    state.writes["PATCH /api/imports/5"] = () => [200, state.imports[0]];
    state.writes["PATCH /api/imports/6"] = () => [200, state.imports[1]];
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    fireEvent.change(within(card).getByLabelText(s.import.whichAccount), {
      target: { value: "new" },
    });
    fireEvent.click(within(card).getByRole("button", { name: s.import.useAccount }));
    fireEvent.click(within(card).getByRole("button", { name: s.import.createAccount }));
    const other = screen.getByRole("article", { name: "other.xlsx" });
    expect(within(other).getByText("Is this file from 7?")).toBeInTheDocument();
    fireEvent.click(within(other).getByRole("button", { name: s.import.yesThisAccount }));
    await waitFor(() => {
      expect(writes("PATCH").map((c) => c.body)).toEqual([
        { new_account: { display_name: "Spark", account_kind: null } },
        { account_id: 7 },
      ]);
    });
  });

  it("says that the account chosen gets the file's number", async () => {
    const question = {
      decision: "choose" as const,
      suggested_account_id: null,
      candidates: [{ account_id: 7, label: "Broker", score: null }],
      needs_kind: false,
      may_create: true,
      default_name: "Excellence",
      number: "12-345",
    };
    state.imports = [
      staged({ id: 5, account_id: null }, { account_question: question, diff: null }),
    ];
    renderPage();
    expect(
      await screen.findByText(/account number is .*12-345.* gets this number/),
    ).toBeInTheDocument();
  });

  it("asks which property a property's file is for, with no new account to make", async () => {
    state.imports = [
      staged(
        { id: 5, account_id: null },
        {
          account_question: {
            decision: "choose",
            suggested_account_id: null,
            candidates: [{ account_id: 7, label: "Flat", score: null }],
            needs_kind: false,
            may_create: false,
            default_name: "Beach flat",
          },
          diff: null,
        },
      ),
    ];
    renderPage();
    const select = await screen.findByLabelText(s.import.whichProperty);
    expect(within(select).queryByText(s.import.newAccount)).not.toBeInTheDocument();
    expect(screen.queryByText(s.import.whichAccount)).not.toBeInTheDocument();
  });

  it("tells a mortgage file with no property to add it first, and words a refusal", async () => {
    const question = {
      decision: "create" as const,
      suggested_account_id: null,
      candidates: [],
      needs_kind: false,
      may_create: false,
      default_name: "Mortgage",
    };
    state.imports = [
      staged({ id: 5, account_id: null }, { account_question: question, diff: null }),
      staged(
        { id: 6, file_name: "second.xlsx", account_id: null },
        {
          account_question: {
            ...question,
            decision: "confirm" as const,
            suggested_account_id: 7,
            candidates: [{ account_id: 7, label: "Flat", score: 0.9 }],
          },
          diff: null,
        },
      ),
    ];
    state.writes["PATCH /api/imports/6"] = () => [409, { code: "property_not_added" }];
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    expect(await within(card).findByText(s.import.addPropertyFirst)).toBeInTheDocument();
    expect(within(card).queryByRole("button", { name: s.import.createAccount })).toBeNull();
    const other = screen.getByRole("article", { name: "second.xlsx" });
    fireEvent.click(within(other).getByRole("button", { name: s.import.yesThisProperty }));
    expect(await within(other).findByText(s.errors.property_not_added)).toBeInTheDocument();
    expect(en.data.upload.property_not_added).toMatch(/Add the property first/);
    expect(he.data.upload.property_not_added.length).toBeGreaterThan(10);
  });

  it.each([
    ["rows", s.import.periodSuggested_rows],
    ["upload", s.import.periodSuggested_upload],
    ["continues", s.import.periodSuggested_continues],
    [null, s.import.periodSuggested],
  ] as const)("says how a suggested period was chosen: %s", async (basis, text) => {
    state.imports = [staged({ id: 5, period_source: "suggested", period_basis: basis })];
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    expect(within(card).getByText(text)).toBeInTheDocument();
    expect(within(card).getByLabelText(s.import.from)).toHaveValue("2026-01-01");
  });

  it("confirms a suggested period and a holdings date from the file", async () => {
    state.imports = [
      staged({ id: 5, period_source: "suggested" }),
      staged(
        {
          id: 6,
          file_name: "holdings.xlsx",
          report_kind: "holdings",
          period_from: null,
          period_to: null,
          as_of: "2026-10-31",
          as_of_source: "file",
        },
        { diff: null, holdings_new: 4, holdings_replaced: 1 },
      ),
    ];
    state.writes["PATCH /api/imports/5"] = () => [200, state.imports[0]];
    state.writes["PATCH /api/imports/6"] = () => [422, { code: "future_date" }];
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    expect(within(card).getByText(s.import.periodSuggested)).toBeInTheDocument();
    fireEvent.change(within(card).getByLabelText(s.import.to), {
      target: { value: "2026-02-28" },
    });
    fireEvent.click(within(card).getByRole("button", { name: s.import.confirmPeriod }));
    const holdings = screen.getByRole("article", { name: "holdings.xlsx" });
    expect(within(holdings).getByText(s.import.asOfFromFile)).toBeInTheDocument();
    fireEvent.click(within(holdings).getByRole("button", { name: s.import.confirmDate }));
    expect(await within(holdings).findByText(s.errors.future_date)).toBeInTheDocument();
    expect(writes("PATCH").map((c) => c.body)).toEqual([
      { period: { start: "2026-01-01", end: "2026-02-28" } },
      { as_of: "2026-10-31" },
    ]);
  });

  it("sends a file's changes one at a time, so no earlier answer undoes a later one", async () => {
    const question = {
      decision: "create" as const,
      suggested_account_id: null,
      candidates: [],
      needs_kind: false,
      may_create: true,
      default_name: "Spark",
    };
    state.imports = [
      staged(
        { id: 5, account_id: null, period_source: "suggested" },
        { account_question: question, diff: null, blockers: ["assign an account"] },
      ),
    ];
    state.writes["PATCH /api/imports/5"] = (body) => {
      const period = (body as { period?: { start: string; end: string } }).period;
      state.imports = state.imports.map((i) =>
        period
          ? { ...i, period_source: "user", period_from: period.start, period_to: period.end }
          : { ...i, account_id: 7 },
      );
      return [200, state.imports[0]];
    };
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    // The first change is made, but its answer is late.
    const answer = globalThis.fetch;
    let release = () => {};
    let held: Promise<void> | null = new Promise<void>((resolve) => {
      release = resolve;
    });
    vi.stubGlobal("fetch", async (request: Request) => {
      const response = await answer(request);
      if (request.method === "PATCH" && held) {
        const wait = held;
        held = null;
        await wait;
      }
      return response;
    });
    const create = within(card).getByRole("button", { name: s.import.createAccount });
    fireEvent.click(create);
    await waitFor(() => {
      expect(writes("PATCH")).toHaveLength(1);
    });
    const confirm = within(card).getByRole("button", { name: s.import.confirmPeriod });
    fireEvent.click(confirm);
    await waitFor(() => {
      expect(confirm).toHaveAttribute("data-loading", "true");
    });
    await act(() => new Promise((resolve) => setTimeout(resolve, 50)));
    expect(writes("PATCH")).toHaveLength(1);

    release();
    await waitFor(() => {
      expect(within(card).queryByText(s.import.periodSuggested)).toBeNull();
    });
    expect(writes("PATCH").map((c) => c.body)).toEqual([
      { new_account: { display_name: "Spark", account_kind: null } },
      { period: { start: "2026-01-01", end: "2026-03-31" } },
    ]);
  });

  it("asks to widen a period shorter than the file's rows, from dates that fit them", async () => {
    const params = { first: "2025-12-30", last: "2026-03-01" };
    const conflict = { code: "rows_outside_period", params, text: "widen it" };
    state.imports = [
      staged(
        { id: 5, period_source: "user", period_from: "2026-01-01", period_to: "2026-01-31" },
        { ready: false, diff: null, conflicts: [conflict], blockers: ["widen it"] },
      ),
    ];
    state.writes["PATCH /api/imports/5"] = () => {
      state.imports = [staged({ id: 5, period_source: "user" })];
      return [200, state.imports[0]];
    };
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    expect(within(card).getAllByText(/30\/12\/2025.*01\/03\/2026/)).toHaveLength(1);
    expect(within(card).getByText(s.import.periodWiden)).toBeInTheDocument();
    expect(within(card).getByLabelText(s.import.from)).toHaveValue("2025-12-30");
    expect(within(card).getByLabelText(s.import.to)).toHaveValue("2026-03-01");
    fireEvent.click(within(card).getByRole("button", { name: s.import.confirmPeriod }));
    await waitFor(() => {
      expect(within(card).queryByText(s.import.periodWiden)).toBeNull();
    });
    expect(writes("PATCH").map((c) => c.body)).toEqual([
      { period: { start: "2025-12-30", end: "2026-03-01" } },
    ]);
  });

  it("says that a report's own period doesn't fit its rows", async () => {
    const params = { first: "2025-12-30", last: "2026-03-01" };
    const conflict = { code: "rows_outside_period", params, text: "widen it" };
    const left = { ready: false, diff: null, conflicts: [conflict], blockers: ["widen it"] };
    state.imports = [staged({ id: 5, period_source: "file" }, left)];
    renderPage();
    expect(await screen.findByText(s.import.periodWiden_file)).toBeInTheDocument();
    expect(screen.queryByText(s.import.periodWiden)).toBeNull();
  });

  it("shows a holdings file's counts, warnings and estimated rows", async () => {
    state.imports = [
      staged(
        {
          id: 6,
          report_kind: "holdings",
          period_from: null,
          period_to: null,
          as_of: "2026-10-31",
          as_of_source: "report",
        },
        {
          diff: null,
          holdings_new: 4,
          holdings_replaced: 2,
          warnings: [
            {
              code: "cash_kept",
              params: { currencies: "USD", as_of: "2026-10-31" },
              text: "keeping the cash already reported",
            },
          ],
          // A code this build doesn't know shows the server's English text.
          conflicts: [{ code: "from_a_newer_server", params: {}, text: "a conflict" }],
          estimated_rows: [
            {
              file_row_index: 1,
              raw_action: "x",
              amount: "1",
              within_from: "2026-01-01",
              within_to: "2026-03-31",
              estimated_date: "2026-02-15",
              basis: "mid-period",
            },
          ],
          blockers: ["a conflict"],
        },
      ),
    ];
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    expect(within(card).getByText(s.import.holdingsReplaced, { exact: false })).toBeInTheDocument();
    expect(
      within(card).getByText(
        "This report has no USD cash, so tik keeps the cash already reported for 31/10/2026.",
      ),
    ).toBeInTheDocument();
    expect(within(card).queryByText("keeping the cash already reported")).toBeNull();
    expect(within(card).getAllByText("a conflict")).toHaveLength(2); // beside the button too
    expect(within(card).getByText(s.import.estimated_one)).toBeInTheDocument();
    expect(within(card).getByRole("button", { name: s.import.confirm })).toBeDisabled();
  });

  it("asks about a held file's action, and saves the answer", async () => {
    state.accounts = [account(7, { display_name: "Broker" })];
    state.health = [health(7, { held_imports: 1 })];
    const held = staged(
      { id: 5 },
      {
        unknown_actions: [{ raw_action: "credit", description: "misc" }],
        blockers: ["map the unknown actions"],
        diff: diff({
          added_rows: [
            {
              value_date: "2026-02-01",
              type: "UNKNOWN",
              raw_action: "credit",
              security_key: null,
              quantity: null,
              amount_ccy: "5",
              currency: "ILS",
              outside_cash: false,
            },
          ],
        }),
      },
    );
    state.imports = [held];
    state.writes["PATCH /api/imports/5"] = () => {
      state.imports = [staged({ id: 5 })];
      state.health = [health(7)];
      return [200, state.imports[0]];
    };
    renderPage();
    const question = await screen.findByRole("article", { name: s.action.kind });
    expect(
      within(question).getByText(
        "Broker has rows with an action tik doesn't know yet. What is it?",
      ),
    ).toBeInTheDocument();
    expect(within(question).getByText("credit · misc")).toBeInTheDocument();
    expect(await screen.findByText("1 open question")).toBeInTheDocument();
    // The file is held, and the account waits for the answer.
    const card = screen.getByRole("article", { name: "report.xlsx" });
    expect(within(card).getByText(s.import.held)).toBeInTheDocument();
    const region = screen.getByRole("region", { name: s.freshness.title });
    expect(await within(region).findByText(s.freshness.status.held)).toBeInTheDocument();

    fireEvent.click(within(question).getByRole("button", { name: s.questions.later }));
    expect(within(question).getByText(s.action.stillOpen)).toBeInTheDocument();
    const save = within(question).getByRole("button", { name: s.questions.save });
    expect(save).toBeDisabled();
    fireEvent.change(within(question).getByLabelText(s.action.typeLabel), {
      target: { value: "DIVIDEND" },
    });
    fireEvent.click(save);
    expect(await within(question).findByText(s.action.done, { exact: false })).toBeInTheDocument();
    expect(writes("PATCH")[0]?.body).toEqual({
      mappings: [{ raw_action: "credit", description: "misc", type: "DIVIDEND" }],
    });
    // The answered card stays after the question leaves the list.
    await waitFor(() => {
      expect(within(card).queryByText(s.import.held)).toBeNull();
    });
    expect(screen.getByRole("article", { name: s.action.kind })).toBeInTheDocument();
    expect(await screen.findByText(s.questions.noneOpen)).toBeInTheDocument();
  });

  it("records a quiet period, or keeps it for a file", async () => {
    state.accounts = [account(7, { display_name: "Bank" })];
    state.quiet = [
      { account_id: 7, start: "2026-10-01", end: "2026-10-31", last_trade: null, question: "" },
      {
        account_id: 7,
        start: "2026-08-01",
        end: "2026-08-31",
        last_trade: "2026-07-20",
        question: "",
      },
    ];
    state.writes["POST /api/health/quiet"] = () => {
      state.quiet = state.quiet.slice(1);
      return [204, null];
    };
    renderPage();
    const [october, august] = await screen.findAllByRole("article", { name: s.quiet.kind });
    if (!october || !august) throw new Error("two cards");
    expect(
      within(october).getByText(
        "Were there any transactions at Bank from 01/10/2026 to 31/10/2026?",
      ),
    ).toBeInTheDocument();
    expect(within(august).getByText(/after 20\/07\/2026/)).toBeInTheDocument();
    fireEvent.click(within(august).getByRole("button", { name: s.quiet.some }));
    expect(within(august).getByText(/Export 01\/08\/2026 to 31\/08\/2026/)).toBeInTheDocument();
    fireEvent.click(within(august).getByRole("button", { name: s.questions.changeAnswer }));
    expect(within(august).getByRole("button", { name: s.quiet.none })).toBeInTheDocument();

    fireEvent.click(within(october).getByRole("button", { name: s.quiet.none }));
    expect(await screen.findByText(/Recorded: no activity at Bank/)).toBeInTheDocument();
    expect(writes("POST")[0]?.body).toEqual({
      account_id: 7,
      start: "2026-10-01",
      end: "2026-10-31",
    });
  });

  it("links a pair of transfers, and says when it failed", async () => {
    state.securities = [security(3, "Index fund")];
    state.pairs = [
      { out_id: 10, in_id: 11, security_id: 3, quantity: "500", business_days: 2 },
      { out_id: 20, in_id: 21, security_id: 3, quantity: "1.5", business_days: 1 },
    ];
    state.writes["POST /api/health/transfers/pairs"] = (body) =>
      (body as { out_id: number }).out_id === 10 ? [204, null] : [409, { code: "not_suggested" }];
    renderPage();
    const [first, second] = await screen.findAllByRole("article", { name: s.transfer.kind });
    if (!first || !second) throw new Error("two cards");
    expect(within(first).getByText(/500 units of Index fund/)).toBeInTheDocument();
    expect(within(second).getByText(/1\.5 units/)).toBeInTheDocument();
    fireEvent.click(within(second).getByRole("button", { name: s.questions.later }));
    expect(within(second).getByText(s.pair.laterNote)).toBeInTheDocument();
    fireEvent.click(within(second).getByRole("button", { name: s.pair.yes }));
    expect(await within(second).findByText(s.errors.not_suggested)).toBeInTheDocument();
    fireEvent.click(within(first).getByRole("button", { name: s.pair.yes }));
    expect(await within(first).findByText(s.pair.done)).toBeInTheDocument();
  });

  it("asks about cash moved between accounts: yes, no, and changing the answer", async () => {
    state.accounts = [
      account(1, { display_name: "Pension" }),
      account(2, { display_name: "Gemel" }),
    ];
    const cashPair = (out: number, inAmount: string): CashPair => ({
      out_id: out,
      in_id: out + 1,
      sender_id: 1,
      account_id: 2,
      currency: "ILS",
      out_amount: "1000",
      in_amount: inAmount,
      out_date: "2026-03-03",
      in_date: "2026-03-04",
      business_days: 1,
    });
    state.cashPairs = [cashPair(10, "1000"), cashPair(20, "995"), cashPair(30, "1000")];
    state.writes["POST /api/health/transfers/pairs"] = (body) =>
      (body as { out_id: number }).out_id === 30 ? [409, { code: "not_suggested" }] : [204, null];
    state.writes["POST /api/health/transfers/outcomes"] = () => [204, null];
    state.writes["DELETE /api/health/transfers/answers/10"] = () => [204, null];
    renderPage();
    const [yes, no, failing] = await screen.findAllByRole("article", { name: s.transfer.kind });
    if (!yes || !no || !failing) throw new Error("three cards");
    expect(
      within(yes).getByText(/left Pension on 03\/03\/2026.*same amount arrived in Gemel/),
    ).toBeInTheDocument();
    expect(within(no).getByText(/995\.00 arrived in Gemel/)).toBeInTheDocument();
    expect(within(yes).getByText(s.cash.why)).toBeInTheDocument();
    fireEvent.click(within(yes).getByRole("button", { name: s.cash.yes }));
    expect(await within(yes).findByText(s.cash.done)).toBeInTheDocument();
    fireEvent.click(within(no).getByRole("button", { name: s.cash.no }));
    expect(await within(no).findByText(s.cash.doneNo)).toBeInTheDocument();
    fireEvent.click(within(failing).getByRole("button", { name: s.cash.yes }));
    expect(await within(failing).findByText(s.errors.not_suggested)).toBeInTheDocument();
    expect(writes("POST").map((c) => [c.path, c.body])).toEqual([
      ["/api/health/transfers/pairs", { out_id: 10, in_id: 11 }],
      ["/api/health/transfers/outcomes", { out_id: 20, in_id: 21, outcome: "not_a_transfer" }],
      ["/api/health/transfers/pairs", { out_id: 30, in_id: 31 }],
    ]);
    fireEvent.click(within(yes).getByRole("button", { name: s.questions.changeAnswer }));
    await waitFor(() => {
      expect(writes("DELETE").map((c) => c.path)).toEqual(["/api/health/transfers/answers/10"]);
    });
  });

  it("lists earlier answers about cash", async () => {
    state.accounts = [account(2, { display_name: "Gemel" })];
    const cash = (out: number, kind: Answered["kind"], outcome: Answered["outcome"]) => ({
      out_id: out,
      kind,
      in_id: kind === "outcome" ? null : out + 1,
      account_id: kind === "outcome" ? null : 2,
      outcome,
      security_id: null,
      quantity: null,
      amount: "1000",
      currency: "ILS",
      value_date: "2026-05-04",
    });
    state.answered = [
      cash(60, "pair", null),
      cash(62, "outcome", "not_a_transfer"),
      {
        ...cash(64, "outcome", "not_a_transfer"),
        deposit_account_id: 2,
        deposit_date: "2026-05-05",
        deposit_amount: "995",
      },
    ];
    renderPage();
    fireEvent.click(await screen.findByRole("button", { name: "Your earlier answers (3)" }));
    const items = within(screen.getByRole("list", { name: s.answered.title })).getAllByRole(
      "listitem",
    );
    expect(items.map((i) => i.textContent)).toEqual([
      expect.stringContaining("₪1,000.00 on 04/05/2026: one move to Gemel."),
      expect.stringContaining("₪1,000.00 on 04/05/2026: not a move between your accounts."),
      expect.stringContaining(
        "₪1,000.00 on 04/05/2026: not a move between your accounts (the ₪995.00 that arrived in Gemel on 05/05/2026).",
      ),
    ]);
  });

  it("adds a transfer's arrival, choosing the account when several fit", async () => {
    state.accounts = [
      account(1, { display_name: "Sender" }),
      account(2, { display_name: "Broker" }),
      account(3, { display_name: "Fund" }),
    ];
    state.securities = [security(9, "Bond fund")];
    const arrival = (out: number, to: number): Arrival => ({
      out_id: out,
      sender_id: 1,
      account_id: to,
      accounts: out === 31 ? [2, 3] : [to],
      security_id: 9,
      quantity: "40",
      value_date: "2026-09-21",
      question: "",
    });
    state.arrivals = [arrival(30, 2), arrival(31, 2), arrival(31, 3), arrival(32, 2)];
    state.pairs = [{ out_id: 32, in_id: 33, security_id: 9, quantity: "40", business_days: 1 }];
    state.writes["POST /api/health/transfers/arrivals"] = () => [204, null];
    renderPage();
    // Out 32 has a pair to link, so it isn't asked about as an arrival too.
    const cards = await screen.findAllByRole("article", { name: s.transfer.kind });
    expect(cards).toHaveLength(3);
    const [, one, many] = cards;
    if (!one || !many) throw new Error("cards");
    expect(
      within(one).getByText(/40 units of Bond fund left Sender on 21\/09\/2026/),
    ).toBeInTheDocument();
    fireEvent.click(within(many).getByRole("button", { name: s.questions.later }));
    expect(within(many).getByText(s.arrival.laterNote)).toBeInTheDocument();
    const save = within(many).getByRole("button", { name: s.questions.save });
    expect(save).toBeDisabled();
    fireEvent.change(within(many).getByLabelText(s.arrival.which), { target: { value: "3" } });
    fireEvent.click(save);
    expect(
      await within(many).findByText(/Recorded: a transfer from Sender to Fund/),
    ).toBeInTheDocument();
    fireEvent.click(within(one).getByRole("button", { name: "Yes, they arrived at Broker" }));
    await waitFor(() => {
      expect(writes("POST").map((c) => c.body)).toEqual([
        { out_id: 31, account_id: 3 },
        { out_id: 30, account_id: 2 },
      ]);
    });
  });

  describe("an investment track", () => {
    const link = (over: Partial<TrackLink> = {}): TrackLink => ({
      account_id: 2,
      fund_type: "comprehensive",
      report_name: "Alpha Growth",
      report_year: 2025,
      suggested_id: 71,
      linked_id: null,
      answered: false,
      open: true,
      candidates: [
        { track_id: 71, name: "Alpha Growth Plus", last_month: "2026-10-01" },
        { track_id: 72, name: "Alpha Bonds", last_month: null },
      ],
      estimate: null,
      ...over,
    });
    const estimate = {
      account_id: 2,
      after: "2025-12-31",
      start: "2026-01-01",
      to: "2026-10-31",
      track_id: 71,
      track_name: "Alpha Growth Plus",
    };

    it("suggests the track the report names, links it, and takes the answer back", async () => {
      state.accounts = [account(2, { display_name: "Pension" })];
      state.tracks = [link()];
      state.writes["PUT /api/health/tracks/2"] = () => {
        state.tracks = [link({ open: false, answered: true, linked_id: 71, estimate })];
        return [204, null];
      };
      state.writes["DELETE /api/health/tracks/2"] = () => {
        state.tracks = [link()];
        return [204, null];
      };
      renderPage();
      const card = await screen.findByRole("article", { name: s.track.kind });
      expect(within(card).getByText("Which investment track is Pension in?")).toBeInTheDocument();
      expect(within(card).getByText("Alpha Growth")).toBeInTheDocument();
      expect(within(card).getByText(/names the track above/)).toBeInTheDocument();
      expect(within(card).getByRole("option", { name: "Alpha Bonds" })).toBeInTheDocument();
      expect(
        within(card).getByRole("option", { name: "Alpha Growth Plus (data to 10/2026)" }),
      ).toBeInTheDocument();
      fireEvent.click(within(card).getByRole("button", { name: /^Yes, .*Alpha Growth Plus/ }));
      expect(
        await within(card).findByText(/Pension is in .*Alpha Growth Plus.* now estimated/),
      ).toBeInTheDocument();
      expect(writes("PUT")[0]?.body).toEqual({ track_id: 71 });
      fireEvent.click(within(card).getByRole("button", { name: s.questions.changeAnswer }));
      expect(await within(card).findByRole("button", { name: s.track.none })).toBeInTheDocument();
      expect(writes("DELETE")).toHaveLength(1);
    });

    it("saves another track from the list, or none of these, or waits", async () => {
      state.accounts = [account(2, { display_name: "Pension" })];
      state.tracks = [link({ suggested_id: null, report_name: null })];
      state.writes["PUT /api/health/tracks/2"] = () => [204, null];
      renderPage();
      const card = await screen.findByRole("article", { name: s.track.kind });
      expect(within(card).getByText(/don't name the track/)).toBeInTheDocument();
      expect(within(card).queryByRole("button", { name: /^Yes/ })).not.toBeInTheDocument();
      fireEvent.click(within(card).getByRole("button", { name: s.questions.later }));
      expect(within(card).getByText(s.track.laterNote)).toBeInTheDocument();
      const save = within(card).getByRole("button", { name: s.questions.save });
      expect(save).toBeDisabled();
      fireEvent.change(within(card).getByLabelText(s.track.which), { target: { value: "72" } });
      fireEvent.click(save);
      expect(await within(card).findByText(/Pension is in .*Alpha Bonds/)).toBeInTheDocument();
      expect(writes("PUT")[0]?.body).toEqual({ track_id: 72 });
    });

    it("records none of these, and says when the track has no returns yet", async () => {
      state.accounts = [
        account(2, { display_name: "Pension" }),
        account(3, { display_name: "Gemel" }),
      ];
      state.tracks = [link(), link({ account_id: 3 })];
      state.writes["PUT /api/health/tracks/2"] = () => [204, null];
      state.writes["PUT /api/health/tracks/3"] = () => {
        state.tracks = [
          link(),
          link({ account_id: 3, open: false, answered: true, linked_id: 71, estimate: null }),
        ];
        return [204, null];
      };
      renderPage();
      const [first, second] = await screen.findAllByRole("article", { name: s.track.kind });
      if (!first || !second) throw new Error("two cards");
      fireEvent.click(within(first).getByRole("button", { name: s.track.none }));
      expect(
        await within(first).findByText(/Pension is in none of these tracks/),
      ).toBeInTheDocument();
      expect(writes("PUT")[0]?.body).toEqual({ track_id: null });
      fireEvent.click(within(second).getByRole("button", { name: /^Yes/ }));
      expect(
        await within(second).findByText(/no returns after the account's latest report/),
      ).toBeInTheDocument();
    });

    it("asks again when a newer report names another track, and lists answered links", async () => {
      state.accounts = [
        account(2, { display_name: "Pension" }),
        account(3, { display_name: "Gemel" }),
      ];
      state.tracks = [
        link({ answered: true, linked_id: 72 }),
        link({ account_id: 3, open: false, answered: true, linked_id: 71, estimate }),
      ];
      state.writes["DELETE /api/health/tracks/3"] = () => {
        state.tracks = state.tracks.map((l) => (l.account_id === 3 ? link({ account_id: 3 }) : l));
        return [204, null];
      };
      renderPage();
      const card = await screen.findByRole("article", { name: s.track.kind });
      expect(within(card).getByText(/names a different track/)).toBeInTheDocument();
      fireEvent.click(await screen.findByRole("button", { name: /Your earlier answers/ }));
      const list = await screen.findByRole("list", { name: s.answered.title });
      expect(within(list).getByText(/Gemel is in .*Alpha Growth Plus/)).toBeInTheDocument();
      fireEvent.click(within(list).getByRole("button", { name: s.questions.changeAnswer }));
      await waitFor(() => {
        expect(writes("DELETE")).toHaveLength(1);
      });
    });

    it("names a linked track that is no longer a candidate", async () => {
      state.accounts = [account(3, { display_name: "Gemel" })];
      state.tracks = [
        link({
          account_id: 3,
          open: false,
          answered: true,
          linked_id: 99,
          candidates: [],
          estimate: { ...estimate, account_id: 3, track_id: 99, track_name: "Old Track" },
        }),
        link({ account_id: 4, open: false, answered: true, linked_id: 98, candidates: [] }),
      ];
      state.accounts.push(account(4, { display_name: "Other" }));
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: /Your earlier answers/ }));
      const list = await screen.findByRole("list", { name: s.answered.title });
      expect(within(list).getByText(/Gemel is in .*Old Track/)).toBeInTheDocument();
      expect(within(list).getByText(/Other is in .*98/)).toBeInTheDocument();
    });
  });

  describe("two entries of one fund", () => {
    const pair = (
      over: Partial<components["schemas"]["SameFundOut"]> = {},
    ): components["schemas"]["SameFundOut"] => ({
      survivor_id: 31,
      duplicate_id: 32,
      shared: false,
      note: {
        code: "same_fund",
        params: {
          security_id: 31,
          security_name: "ABCD LN",
          broker: "excellence",
          other_id: 32,
          other_name: "Example Index ETF",
          other_broker: "ibkr",
        },
        text: "Are ABCD LN (excellence) and Example Index ETF (ibkr) the same fund?",
      },
      ...over,
    });

    it("names both entries with their brokers, and a yes joins them for good", async () => {
      state.sameFunds = [pair()];
      state.writes["POST /api/health/same-funds"] = () => {
        state.sameFunds = [];
        return [204, null];
      };
      renderPage();
      const card = await screen.findByRole("article", { name: s.sameFund.kind });
      expect(card).toHaveTextContent(
        "Are ABCD LN (Excellence) and Example Index ETF (Interactive Brokers) the same fund?",
      );
      // Each name opens its own drawer.
      expect(
        within(card).getAllByRole("button", { name: /ABCD LN|Example Index ETF/ }),
      ).toHaveLength(2);
      expect(card).toHaveTextContent("can't be undone");
      fireEvent.click(within(card).getByRole("button", { name: s.sameFund.yes }));
      expect(
        await within(card).findByText(
          /Joined: .*ABCD LN.* and .*Example Index ETF.* are now one entry/,
        ),
      ).toBeInTheDocument();
      expect(writes("POST")[0]?.body).toEqual({ survivor_id: 31, duplicate_id: 32, same: true });
      // Nothing to change back: no "change answer".
      expect(within(card).queryByRole("button", { name: s.questions.changeAnswer })).toBeNull();
    });

    it("remembers a no, and waits on not now", async () => {
      state.sameFunds = [pair()];
      state.writes["POST /api/health/same-funds"] = () => {
        state.sameFunds = [];
        return [204, null];
      };
      renderPage();
      const card = await screen.findByRole("article", { name: s.sameFund.kind });
      fireEvent.click(within(card).getByRole("button", { name: s.questions.later }));
      expect(within(card).getByText(/keeps the question open/)).toBeInTheDocument();
      expect(writes("POST")).toHaveLength(0);
      fireEvent.click(within(card).getByRole("button", { name: s.sameFund.no }));
      expect(await within(card).findByText(/won't ask about them again/)).toBeInTheDocument();
      expect(writes("POST")[0]?.body).toEqual({ survivor_id: 31, duplicate_id: 32, same: false });
    });

    it("tells an administrator that a shared pair changes for everyone", async () => {
      state.sameFunds = [pair({ shared: true })];
      renderPage();
      const card = await screen.findByRole("article", { name: s.sameFund.kind });
      expect(card).toHaveTextContent("for every portfolio that holds either");
    });

    it("names a pair without brokers or links where the portfolio holds neither", async () => {
      state.sameFunds = [
        pair({
          shared: true,
          note: {
            code: "same_fund",
            params: {
              security_name: "ABCD LN",
              broker: "",
              other_name: "Example Index ETF",
              other_broker: "",
            },
            text: "x",
          },
        }),
      ];
      renderPage();
      const card = await screen.findByRole("article", { name: s.sameFund.kind });
      expect(card).toHaveTextContent("Are ABCD LN and Example Index ETF the same fund?");
      expect(within(card).queryByRole("button", { name: /ABCD LN/ })).toBeNull();
    });

    it("lets an administrator answer a shared pair even as a viewer", async () => {
      state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
      state.sameFunds = [pair({ shared: true })];
      renderPage();
      const card = await screen.findByRole("article", { name: s.sameFund.kind });
      expect(within(card).getByRole("button", { name: s.sameFund.yes })).toBeInTheDocument();
    });

    it("leaves the answer to a manager", async () => {
      state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
      state.sameFunds = [pair()];
      renderPage();
      const card = await screen.findByRole("article", { name: s.sameFund.kind });
      expect(within(card).queryByRole("button", { name: s.sameFund.yes })).toBeNull();
    });

    it("is worded in Hebrew too", async () => {
      state.sameFunds = [pair()];
      renderPage("he");
      const card = await screen.findByRole("article", { name: he.data.sameFund.kind });
      expect(card).toHaveTextContent("הן אותה קרן?");
      expect(card).toHaveTextContent("אקסלנס");
    });
  });

  describe("a security that no list has", () => {
    type Kind = components["schemas"]["KindQuestionOut"];
    const unknown = (over: Partial<Kind> = {}): Kind => ({
      security_id: 41,
      shared: false,
      found: false,
      answer: null,
      note: {
        code: "what_kind",
        params: { security_id: 41, security_name: "Old paper", number: "1111111" },
        text: "What is Old paper (security number 1111111)?",
      },
      ...over,
    });
    const kindCard = () => screen.findByRole("article", { name: s.whatKind.kind });

    it("asks what it is, and the answer can be changed", async () => {
      state.kinds = [unknown()];
      state.writes["POST /api/health/kinds"] = () => {
        state.kinds = [unknown({ answer: "bond" })];
        return [204, null];
      };
      renderPage();
      const card = await kindCard();
      expect(card).toHaveTextContent("What is Old paper (security number 1111111)?");
      expect(card).not.toHaveTextContent(s.whatKind.shared);
      for (const name of ["Bond", "Mutual fund", "Money market fund", "Share", "ETF"]) {
        expect(within(card).getByRole("button", { name })).toBeInTheDocument();
      }
      fireEvent.click(within(card).getByRole("button", { name: s.questions.later }));
      expect(within(card).getByText(/keeps the question open/)).toBeInTheDocument();
      expect(writes("POST")).toHaveLength(0);
      fireEvent.click(within(card).getByRole("button", { name: "Bond" }));
      expect(await within(card).findByText(/Recorded: .*Old paper.*Bond/)).toBeInTheDocument();
      expect(writes("POST")[0]?.body).toEqual({
        security_id: 41,
        kind: "bond",
        replaces: null,
      });
      // Changing it erases nothing: the answer stays until another is picked.
      fireEvent.click(within(card).getByRole("button", { name: s.questions.changeAnswer }));
      expect(within(card).getByText(/tik has it as "Bond"/)).toBeInTheDocument();
      expect(within(card).queryByRole("button", { name: s.questions.later })).toBeNull();
      expect(writes("POST")).toHaveLength(1);
      fireEvent.click(within(card).getByRole("button", { name: "Share" }));
      expect(await within(card).findByText(/Recorded: .*Old paper.*Share/)).toBeInTheDocument();
      expect(writes("POST")[1]?.body).toEqual({
        security_id: 41,
        kind: "stock",
        replaces: "bond",
      });
    });

    it("names no number for one bought abroad, whose answer can be changed (#38)", async () => {
      state.kinds = [
        unknown({
          answer: "bond",
          note: {
            code: "what_kind_foreign",
            params: { security_id: 41, security_name: "Foreign paper" },
            text: "What is Foreign paper?",
          },
        }),
      ];
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: /earlier answer/i }));
      fireEvent.click(await screen.findByRole("button", { name: s.questions.changeAnswer }));
      const card = await kindCard();
      expect(card).toHaveTextContent("What is Foreign paper?");
      expect(card).toHaveTextContent(s.whatKind.whyForeign);
      expect(card).not.toHaveTextContent(s.whatKind.why);
    });

    it("lists a bond the refresh found, for an administrator to correct (#494)", async () => {
      state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
      const note = {
        code: "what_kind_foreign",
        params: { security_id: 41, security_name: "Foreign paper" },
        text: "What is Foreign paper?",
      };
      state.kinds = [unknown({ answer: "bond", found: true, note })];
      state.writes["POST /api/health/kinds"] = () => {
        state.kinds = [unknown({ answer: "stock", note })];
        return [204, null];
      };
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: /earlier answer/i }));
      const list = screen.getByRole("list", { name: s.answered.title });
      expect(list).toHaveTextContent(/tik looked up .*Foreign paper.* and found that it is a bond/);
      expect(list).not.toHaveTextContent("Recorded");
      expect(screen.queryByRole("article", { name: s.whatKind.kind })).toBeNull();
      fireEvent.click(within(list).getByRole("button", { name: s.questions.changeAnswer }));
      const card = await kindCard();
      expect(card).toHaveTextContent(s.whatKind.whyFound);
      fireEvent.click(within(card).getByRole("button", { name: "Share" }));
      expect(await within(card).findByText(/Recorded: .*Foreign paper.*Share/)).toBeInTheDocument();
      expect(writes("POST")[0]?.body).toEqual({
        security_id: 41,
        kind: "stock",
        replaces: "bond",
      });
    });

    it("answers money market with its own kind", async () => {
      state.kinds = [unknown()];
      state.writes["POST /api/health/kinds"] = () => {
        state.kinds = [unknown({ answer: "money_market" })];
        return [204, null];
      };
      renderPage();
      const card = await kindCard();
      fireEvent.click(within(card).getByRole("button", { name: "Money market fund" }));
      expect(
        await within(card).findByText(/Recorded: .*Old paper.*Money market fund/),
      ).toBeInTheDocument();
      expect(writes("POST")[0]?.body).toEqual({
        security_id: 41,
        kind: "money_market",
        replaces: null,
      });
    });

    describe("what a mutual fund holds", () => {
      const fig = (
        pct: string,
        basis: components["schemas"]["FundFigureOut"]["basis"],
        estimated = false,
      ) => ({
        pct,
        basis,
        estimated,
        as_of: null,
        detail: null,
      });
      const holds = (
        over: Partial<NonNullable<Kind["holdings"]>> = {},
      ): NonNullable<Kind["holdings"]> => ({
        asset_class: null,
        stocks: null,
        bonds: null,
        ...over,
      });
      const earlier = async () => {
        fireEvent.click(await screen.findByRole("button", { name: /earlier answer/i }));
        return screen.getByRole("list", { name: s.answered.title });
      };

      it("says it is unclassified when nothing is known, and links to the fund details", async () => {
        state.securities = [{ ...security(41, "Old paper"), kind: "mutual_fund" }];
        state.kinds = [unknown({ answer: "mutual_fund", holdings: holds() })];
        renderPage();
        const list = await earlier();
        expect(
          within(list).getByText(s.whatKind.holdingsUnknown, { exact: false }),
        ).toBeInTheDocument();
        // Not a question: nothing opens and the open count stays zero.
        expect(screen.queryByRole("article", { name: s.whatKind.kind })).toBeNull();
        fireEvent.click(within(list).getByRole("button", { name: s.whatKind.holdingsTell }));
        const drawer = await screen.findByRole("dialog");
        expect(await within(drawer).findByText(en.fund.title)).toBeInTheDocument();
        await waitFor(() => {
          expect(drawer.querySelector('[data-fb="fund-section"]')).toHaveFocus();
        });
      });

      it("shows the figures with where they come from, once when the source is shared", async () => {
        state.kinds = [
          unknown({
            answer: "mutual_fund",
            holdings: holds({ stocks: fig("30", "manual"), bonds: fig("70", "manual") }),
          }),
        ];
        renderPage();
        const list = await earlier();
        expect(list).toHaveTextContent("Holds 30% stocks and 70% bonds (your entry).");
        expect(
          within(list).getByRole("button", { name: s.whatKind.holdingsEdit }),
        ).toBeInTheDocument();
      });

      it("words each figure's source when they differ, and marks an estimate", async () => {
        state.kinds = [
          unknown({
            answer: "mutual_fund",
            holdings: holds({ stocks: fig("30", "manual"), bonds: fig("70", "band", true) }),
          }),
        ];
        renderPage();
        const list = await earlier();
        expect(list).toHaveTextContent(
          "Holds 30% stocks (your entry) and 70% bonds (TASE exposure band, estimated).",
        );
      });

      it("says a bond figure alone leaves the fund unclassified", async () => {
        state.kinds = [
          unknown({ answer: "mutual_fund", holdings: holds({ bonds: fig("100", "manual") }) }),
        ];
        renderPage();
        const list = await earlier();
        expect(list).toHaveTextContent(
          `Holds 100% bonds (your entry). ${s.whatKind.holdingsNoStocks}`,
        );
      });

      it("offers a manager who isn't the administrator only a look", async () => {
        state.writes["GET /api/me"] = () => [
          200,
          { id: 2, email: "a@b.c", name: "n", locale: "en", is_local: false, is_admin: false },
        ];
        state.kinds = [unknown({ answer: "mutual_fund", holdings: holds() })];
        renderPage();
        const list = await earlier();
        expect(
          await within(list).findByRole("button", { name: s.whatKind.holdingsSee }),
        ).toBeInTheDocument();
        expect(within(list).queryByRole("button", { name: s.whatKind.holdingsTell })).toBeNull();
      });

      it("says the class the user set", async () => {
        state.kinds = [
          unknown({ answer: "mutual_fund", holdings: holds({ asset_class: "bonds" }) }),
        ];
        renderPage();
        const list = await earlier();
        expect(list).toHaveTextContent("Counts as bonds in your allocation (your choice).");
      });

      it("shows the line on the card once the user answers mutual fund", async () => {
        state.kinds = [unknown()];
        state.writes["POST /api/health/kinds"] = () => {
          state.kinds = [
            unknown({ answer: "mutual_fund", holdings: holds({ stocks: fig("100", "funder") }) }),
          ];
          return [204, null];
        };
        renderPage();
        const card = await kindCard();
        expect(card).not.toHaveTextContent("Holds");
        fireEvent.click(within(card).getByRole("button", { name: "Mutual fund" }));
        await waitFor(() => {
          expect(card).toHaveTextContent("Holds 100% stocks (Funder).");
        });
      });

      it("shows nothing under a bond", async () => {
        state.kinds = [unknown({ answer: "bond" })];
        renderPage();
        const list = await earlier();
        expect(list).toHaveTextContent("Old paper");
        expect(list).not.toHaveTextContent("Holds");
        expect(list).not.toHaveTextContent(s.whatKind.holdingsUnknown);
      });

      it("is worded in Hebrew", async () => {
        state.kinds = [unknown({ answer: "mutual_fund", holdings: holds() })];
        renderPage("he");
        fireEvent.click(await screen.findByRole("button", { name: /התשובות הקודמות/ }));
        expect(
          await screen.findByText(he.data.whatKind.holdingsUnknown, { exact: false }),
        ).toBeInTheDocument();
      });
    });

    it("says why when the question closed meanwhile", async () => {
      state.kinds = [unknown()];
      state.writes["POST /api/health/kinds"] = () => [
        409,
        { code: "question_closed", message: "x", details: {} },
      ];
      renderPage();
      const card = await kindCard();
      fireEvent.click(within(card).getByRole("button", { name: "ETF" }));
      expect(await within(card).findByRole("alert")).toBeInTheDocument();
    });

    it("changes the answer that someone else gave meanwhile, after a refusal", async () => {
      state.kinds = [unknown()];
      state.writes["POST /api/health/kinds"] = () => {
        state.kinds = [unknown({ answer: "bond" })];
        return [204, null];
      };
      renderPage();
      const card = await kindCard();
      fireEvent.click(within(card).getByRole("button", { name: "Bond" }));
      fireEvent.click(await within(card).findByRole("button", { name: s.questions.changeAnswer }));
      state.writes["POST /api/health/kinds"] = () => {
        state.kinds = [unknown({ answer: "stock" })];
        return [409, { code: "question_closed", message: "x", details: {} }];
      };
      fireEvent.click(within(card).getByRole("button", { name: "ETF" }));
      expect(await within(card).findByText(/tik has it as "Share"/)).toBeInTheDocument();
      state.writes["POST /api/health/kinds"] = () => [204, null];
      fireEvent.click(within(card).getByRole("button", { name: "ETF" }));
      expect(await within(card).findByText(/Recorded: .*Old paper.*ETF/)).toBeInTheDocument();
      expect(writes("POST")[2]?.body).toEqual({ security_id: 41, kind: "etf", replaces: "stock" });
    });

    it("lists an earlier answer, which opens its card again to be changed", async () => {
      state.kinds = [unknown({ answer: "stock" })];
      state.writes["POST /api/health/kinds"] = () => {
        state.kinds = [unknown({ answer: "etf" })];
        return [204, null];
      };
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: /earlier answer/i }));
      const list = screen.getByRole("list", { name: s.answered.title });
      expect(within(list).getByText(/Recorded: .*Old paper.*Share/)).toBeInTheDocument();
      fireEvent.click(within(list).getByRole("button", { name: s.questions.changeAnswer }));
      const card = await kindCard();
      expect(within(card).getByText(/tik has it as "Share"/)).toBeInTheDocument();
      fireEvent.click(within(card).getByRole("button", { name: "ETF" }));
      expect(await within(card).findByText(/Recorded: .*Old paper.*ETF/)).toBeInTheDocument();
      expect(writes("POST")[0]?.body).toEqual({ security_id: 41, kind: "etf", replaces: "stock" });
    });

    it("is an administrator's when others hold it, even as a viewer, and else a manager's", async () => {
      state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
      state.kinds = [unknown({ shared: true }), unknown({ security_id: 42 })];
      renderPage();
      const [shared, own] = await screen.findAllByRole("article", { name: s.whatKind.kind });
      if (!shared || !own) throw new Error("two cards expected");
      expect(shared).toHaveTextContent(s.whatKind.shared);
      expect(within(shared).getByRole("button", { name: "Bond" })).toBeInTheDocument();
      expect(within(own).queryByRole("button", { name: "Bond" })).toBeNull();
    });

    it("names one that only other portfolios hold without opening its details", async () => {
      const elsewhere = (over: Partial<Kind> = {}) =>
        unknown({
          shared: true,
          note: { ...unknown().note, params: { security_name: "Old paper", number: "1111111" } },
          ...over,
        });
      state.kinds = [elsewhere()];
      state.writes["POST /api/health/kinds"] = () => {
        state.kinds = [elsewhere({ answer: "mutual_fund", holdings: null })];
        return [204, null];
      };
      renderPage();
      const card = await kindCard();
      expect(card).toHaveTextContent("What is Old paper (security number 1111111)?");
      expect(card).toHaveTextContent(s.whatKind.shared);
      expect(within(card).queryByRole("button", { name: "Old paper" })).toBeNull();
      fireEvent.click(within(card).getByRole("button", { name: "Mutual fund" }));
      expect(await within(card).findByText(/Recorded: .*Old paper.*fund/)).toBeInTheDocument();
      expect(writes("POST")[0]?.body).toEqual({
        security_id: 41,
        kind: "mutual_fund",
        replaces: null,
      });
      expect(within(card).queryByText(s.whatKind.holdingsUnknown)).toBeNull();
    });

    it("is worded in Hebrew too", async () => {
      state.kinds = [unknown()];
      renderPage("he");
      const card = await screen.findByRole("article", { name: he.data.whatKind.kind });
      expect(card).toHaveTextContent("מספר נייר 1111111");
      expect(within(card).getByRole("button", { name: "אג״ח" })).toBeInTheDocument();
    });
  });

  describe("an emptied account", () => {
    const ask = (over: Partial<ClosedQuestion> = {}): ClosedQuestion => ({
      account_id: 2,
      data_as_of: "2026-06-30",
      answer: null,
      open: true,
      ...over,
    });

    it("asks if it is closed, records the answer for that data, and takes it back", async () => {
      state.accounts = [account(2, { display_name: "Old pension" })];
      state.closed = [ask()];
      state.writes["PUT /api/health/closed/2"] = () => {
        state.closed = [ask({ open: false, answer: "closed" })];
        return [204, null];
      };
      state.writes["DELETE /api/health/closed/2"] = () => {
        state.closed = [ask()];
        return [204, null];
      };
      renderPage();
      const card = await screen.findByRole("article", { name: s.closed.kind });
      expect(card).toHaveTextContent(
        /Old pension.? ended at zero on 30\/06\/2026\. Is it closed\?/,
      );
      fireEvent.click(within(card).getByRole("button", { name: s.closed.yes }));
      expect(await within(card).findByText(/Old pension.* is closed/)).toBeInTheDocument();
      expect(writes("PUT")[0]?.body).toEqual({ closed: true, data_as_of: "2026-06-30" });
      fireEvent.click(within(card).getByRole("button", { name: s.questions.changeAnswer }));
      expect(await within(card).findByRole("button", { name: s.closed.no })).toBeInTheDocument();
      expect(writes("DELETE")).toHaveLength(1);
    });

    it("keeps the account open on a no, and waits on not now", async () => {
      state.accounts = [account(2, { display_name: "Old pension" })];
      state.closed = [ask()];
      state.writes["PUT /api/health/closed/2"] = () => {
        state.closed = [ask({ open: false, answer: "kept_open" })];
        return [204, null];
      };
      renderPage();
      const card = await screen.findByRole("article", { name: s.closed.kind });
      fireEvent.click(within(card).getByRole("button", { name: s.questions.later }));
      expect(within(card).getByText(/keeps the question open/)).toBeInTheDocument();
      fireEvent.click(within(card).getByRole("button", { name: s.closed.no }));
      expect(await screen.findByText(/Recorded: .* is still open/)).toBeInTheDocument();
      expect(writes("PUT")[0]?.body).toEqual({ closed: false, data_as_of: "2026-06-30" });
    });

    it("lists answers among the earlier ones, to change them", async () => {
      state.accounts = [account(2, { display_name: "Old pension" })];
      state.closed = [ask({ open: false, answer: "closed" })];
      state.writes["DELETE /api/health/closed/2"] = () => {
        state.closed = [ask()];
        return [204, null];
      };
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: /Your earlier answers/ }));
      const list = await screen.findByRole("list", { name: s.answered.title });
      expect(
        within(list).getByText(/Old pension.* is closed: its data ends on 30\/06\/2026/),
      ).toBeInTheDocument();
      fireEvent.click(within(list).getByRole("button", { name: s.questions.changeAnswer }));
      await waitFor(() => {
        expect(writes("DELETE")).toHaveLength(1);
      });
    });

    it("shows the closed state in the accounts table, with its last day and no export steps", async () => {
      state.accounts = [account(2, { display_name: "Old pension" })];
      state.health = [
        health(2, {
          data_as_of: "2026-06-30",
          closed: true,
          due_by: null,
          due_through: null,
        }),
      ];
      renderPage();
      const table = await screen.findByRole("table");
      const row = within(table).getByRole("row", { name: /Old pension/ });
      expect(within(row).getByText(s.freshness.status.closed)).toBeInTheDocument();
      expect(within(row).getByText(/Closed: its data ends on 30\/06\/2026/)).toBeInTheDocument();
      expect(within(row).queryByRole("button", { name: s.freshness.whatToExport })).toBeNull();
      expect(within(row).queryByText(/was due by/)).toBeNull();
    });

    it("reads the data again after a refused answer: newer data is a new card", async () => {
      state.accounts = [account(2, { display_name: "Old pension" })];
      state.closed = [ask()];
      state.writes["PUT /api/health/closed/2"] = () => {
        state.closed = [ask({ data_as_of: "2026-09-30" })];
        return [409, { code: "data_moved", message: "", details: {} }];
      };
      renderPage();
      const card = await screen.findByRole("article", { name: s.closed.kind });
      fireEvent.click(within(card).getByRole("button", { name: s.closed.yes }));
      // The newer data is a new question (its own card), and the next answer sends its date.
      const fresh = await screen.findByText(/ended at zero on 30\/09\/2026/);
      const next = fresh.closest("article");
      expect(next).not.toBeNull();
      expect(next?.id).toBe("q-closed-2-2026-09-30");
      expect(card.id).toBe("q-closed-2-2026-06-30");
      expect(card).not.toBeInTheDocument();
      expect(writes("PUT")[0]?.body).toEqual({ closed: true, data_as_of: "2026-06-30" });
    });

    it("lets a viewer read the question but not answer it", async () => {
      state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
      state.accounts = [account(2, { display_name: "Old pension" })];
      state.closed = [ask()];
      renderPage();
      const card = await screen.findByRole("article", { name: s.closed.kind });
      expect(within(card).queryByRole("button", { name: s.closed.yes })).toBeNull();
    });
  });

  it("asks what happened to units no account received, and takes the answer back", async () => {
    state.accounts = [account(1, { display_name: "Sender" })];
    state.securities = [security(9, "Bond fund")];
    const unmatched: Unmatched = {
      out_id: 40,
      sender_id: 1,
      security_id: 9,
      quantity: "12",
      value_date: "2026-03-02",
      question: "",
    };
    state.unmatched = [unmatched];
    state.writes["POST /api/health/transfers/outcomes"] = () => {
      state.unmatched = [];
      return [204, null];
    };
    state.writes["DELETE /api/health/transfers/answers/40"] = () => {
      state.unmatched = [unmatched];
      return [204, null];
    };
    renderPage();
    const card = await screen.findByRole("article", { name: s.transfer.kind });
    expect(
      within(card).getByText(/12 units of Bond fund left Sender on 02\/03\/2026/),
    ).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: s.questions.later }));
    expect(within(card).getByText(s.arrival.laterNote)).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: s.outcome.given }));
    expect(await within(card).findByText(/Recorded: the units were given/)).toBeInTheDocument();
    expect(writes("POST")[0]?.body).toEqual({ out_id: 40, outcome: "given" });
    fireEvent.click(within(card).getByRole("button", { name: s.questions.changeAnswer }));
    expect(await within(card).findByRole("button", { name: s.outcome.sold })).toBeInTheDocument();
    expect(writes("DELETE")).toHaveLength(1);
  });

  it("leads a 'no' on an arrival to what happened, with a way back", async () => {
    state.accounts = [
      account(1, { display_name: "Sender" }),
      account(2, { display_name: "Broker" }),
    ];
    state.securities = [security(9, "Bond fund")];
    state.arrivals = [
      {
        out_id: 30,
        sender_id: 1,
        account_id: 2,
        accounts: [2],
        security_id: 9,
        quantity: "40",
        value_date: "2026-09-21",
        question: "",
      },
    ];
    state.writes["POST /api/health/transfers/outcomes"] = () => [
      409,
      { code: "not_an_open_transfer" },
    ];
    renderPage();
    const card = await screen.findByRole("article", { name: s.transfer.kind });
    fireEvent.click(within(card).getByRole("button", { name: s.arrival.no }));
    expect(within(card).getByText(s.outcome.prompt)).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: s.outcome.back }));
    fireEvent.click(within(card).getByRole("button", { name: s.arrival.no }));
    fireEvent.click(within(card).getByRole("button", { name: s.outcome.elsewhere }));
    expect(await within(card).findByText(s.errors.not_an_open_transfer)).toBeInTheDocument();
  });

  it("records an outcome from an arrival card and changes a linked pair", async () => {
    state.accounts = [
      account(1, { display_name: "Sender" }),
      account(2, { display_name: "Broker" }),
    ];
    state.securities = [security(9, "Bond fund")];
    state.arrivals = [
      {
        out_id: 30,
        sender_id: 1,
        account_id: 2,
        accounts: [2],
        security_id: 9,
        quantity: "40",
        value_date: "2026-09-21",
        question: "",
      },
    ];
    state.pairs = [{ out_id: 50, in_id: 51, security_id: 9, quantity: "5", business_days: 1 }];
    state.writes["POST /api/health/transfers/outcomes"] = () => {
      state.arrivals = [];
      return [204, null];
    };
    state.writes["POST /api/health/transfers/pairs"] = () => {
      state.pairs = [];
      return [204, null];
    };
    state.writes["DELETE /api/health/transfers/answers/50"] = () => [409, { code: "not_answered" }];
    renderPage();
    const [pair, arrival] = await screen.findAllByRole("article", { name: s.transfer.kind });
    if (!pair || !arrival) throw new Error("two cards");
    fireEvent.click(within(arrival).getByRole("button", { name: s.arrival.no }));
    fireEvent.click(within(arrival).getByRole("button", { name: s.outcome.sold }));
    expect(await within(arrival).findByText(/were sold outside/)).toBeInTheDocument();
    fireEvent.click(within(pair).getByRole("button", { name: s.pair.yes }));
    expect(await within(pair).findByText(s.pair.done)).toBeInTheDocument();
    fireEvent.click(within(pair).getByRole("button", { name: s.questions.changeAnswer }));
    expect(await within(pair).findByText(s.errors.not_answered)).toBeInTheDocument();
  });

  it("changes a quiet period answer through its confirmed record", async () => {
    state.accounts = [account(7, { display_name: "Bank" })];
    const quiet = {
      account_id: 7,
      start: "2026-10-01",
      end: "2026-10-31",
      last_trade: null,
      question: "",
    };
    state.quiet = [quiet];
    state.writes["POST /api/health/quiet"] = () => {
      state.quiet = [];
      state.confirmedQuiet = [
        { id: 3, account_id: 7, start: "2026-10-01", end: "2026-10-31", confirmed_at: "x" },
      ];
      return [204, null];
    };
    state.writes["DELETE /api/health/quiet/3"] = () => {
      state.quiet = [quiet];
      state.confirmedQuiet = [];
      return [204, null];
    };
    renderPage();
    const card = await screen.findByRole("article", { name: s.quiet.kind });
    fireEvent.click(within(card).getByRole("button", { name: s.quiet.none }));
    const change = await within(card).findByRole("button", { name: s.questions.changeAnswer });
    fireEvent.click(change);
    expect(await within(card).findByRole("button", { name: s.quiet.none })).toBeInTheDocument();
    expect(writes("DELETE").map((c) => c.path)).toEqual(["/api/health/quiet/3"]);
  });

  describe("a change in units between old statements", () => {
    const question = (over: Partial<SplitQuestion> = {}): SplitQuestion => ({
      account_id: 7,
      security_id: 9,
      security_name: "Bond fund",
      start: "2020-03-31",
      end: "2020-04-30",
      units_before: "100",
      units_after: "200",
      ...over,
    });
    beforeEach(() => {
      state.accounts = [account(7, { display_name: "Bank" })];
      state.securities = [security(9, "Bond fund")];
    });

    it("asks whether it was a split or a purchase, and says what waits for the answer", async () => {
      state.splits = [question()];
      renderPage();
      const card = await screen.findByRole("article", { name: s.splits.kind });
      expect(card).toHaveTextContent(
        "Between 31/03/2020 and 30/04/2020, the units of Bond fund in Bank went from 100 to 200, while the price of one unit moved the other way. Was it a split or bonus shares?",
      );
      expect(card).toHaveTextContent("history of Bank before 30/04/2020 isn't counted");
      // The security opens its details.
      expect(within(card).getByRole("button", { name: "Bond fund" })).toBeInTheDocument();
      expect(within(card).getByRole("button", { name: s.splits.yes })).toBeInTheDocument();
      expect(within(card).getByRole("button", { name: s.splits.bought })).toBeInTheDocument();
      expect(within(card).queryByRole("button", { name: s.splits.sold })).toBeNull();
    });

    it("offers 'I sold' when the units fell", async () => {
      state.splits = [question({ units_before: "200", units_after: "100" })];
      renderPage();
      const card = await screen.findByRole("article", { name: s.splits.kind });
      expect(within(card).getByRole("button", { name: s.splits.sold })).toBeInTheDocument();
      expect(within(card).queryByRole("button", { name: s.splits.bought })).toBeNull();
    });

    it("records a split, then takes the answer back", async () => {
      state.splits = [question()];
      state.writes["POST /api/health/splits"] = () => {
        state.splits = [];
        state.splitAnswers = [
          {
            id: 5,
            account_id: 7,
            security_id: 9,
            security_name: "Bond fund",
            start: "2020-03-31",
            end: "2020-04-30",
            split: true,
          },
        ];
        return [204, null];
      };
      state.writes["DELETE /api/health/splits/5"] = () => {
        state.splits = [question()];
        state.splitAnswers = [];
        return [204, null];
      };
      renderPage();
      const card = await screen.findByRole("article", { name: s.splits.kind });
      fireEvent.click(within(card).getByRole("button", { name: s.splits.yes }));
      expect(await within(card).findByRole("status")).toHaveTextContent(
        "Recorded: a split or bonus shares of Bond fund in Bank",
      );
      expect(writes("POST").map((c) => c.body)).toEqual([
        {
          account_id: 7,
          security_id: 9,
          start: "2020-03-31",
          end: "2020-04-30",
          split: true,
        },
      ]);
      fireEvent.click(await within(card).findByRole("button", { name: s.questions.changeAnswer }));
      expect(await within(card).findByRole("button", { name: s.splits.yes })).toBeInTheDocument();
      expect(writes("DELETE").map((c) => c.path)).toEqual(["/api/health/splits/5"]);
    });

    it("records a purchase", async () => {
      state.splits = [question()];
      state.writes["POST /api/health/splits"] = () => [204, null];
      renderPage();
      const card = await screen.findByRole("article", { name: s.splits.kind });
      fireEvent.click(within(card).getByRole("button", { name: s.splits.bought }));
      expect(await within(card).findByRole("status")).toHaveTextContent(
        "Recorded: you bought Bond fund in Bank",
      );
      expect(writes("POST")[0]?.body).toMatchObject({ split: false });
    });

    it("lists answers among the earlier ones, and words a refused change", async () => {
      state.splitAnswers = [
        {
          id: 6,
          account_id: 7,
          security_id: 9,
          security_name: "Bond fund",
          start: "2020-03-31",
          end: "2020-04-30",
          split: false,
        },
      ];
      state.writes["DELETE /api/health/splits/6"] = () => [404, { code: "split_answer_not_found" }];
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "Your earlier answers (1)" }));
      const list = await screen.findByRole("list", { name: s.answered.title });
      expect(list).toHaveTextContent("a purchase or sale, not a split");
      fireEvent.click(within(list).getByRole("button", { name: s.questions.changeAnswer }));
      expect(await screen.findByText(s.errors.split_answer_not_found)).toBeInTheDocument();
    });

    it("leaves a viewer to read it", async () => {
      state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
      state.splits = [question()];
      renderPage();
      const card = await screen.findByRole("article", { name: s.splits.kind });
      expect(within(card).queryByRole("button", { name: s.splits.yes })).toBeNull();
    });
  });

  it("lists earlier answers, and changes one", async () => {
    state.accounts = [account(2, { display_name: "Broker" }), account(7, { display_name: "Bank" })];
    state.securities = [security(9, "Bond fund")];
    const answered = (out: number, kind: Answered["kind"], outcome: Answered["outcome"]) => ({
      out_id: out,
      kind,
      in_id: kind === "outcome" ? null : out + 1,
      account_id: kind === "outcome" ? null : 2,
      outcome,
      security_id: 9,
      quantity: "3",
      value_date: "2026-05-04",
    });
    state.answered = [
      answered(60, "pair", null),
      answered(62, "arrival", null),
      answered(64, "outcome", "elsewhere"),
    ];
    state.confirmedQuiet = [
      { id: 8, account_id: 7, start: "2026-01-01", end: "2026-01-31", confirmed_at: "x" },
    ];
    state.writes["DELETE /api/health/transfers/answers/62"] = () => [204, null];
    state.writes["DELETE /api/health/quiet/8"] = () => [404, { code: "quiet_period_not_found" }];
    renderPage();
    const show = await screen.findByRole("button", { name: "Your earlier answers (4)" });
    fireEvent.click(show);
    const list = screen.getByRole("list", { name: s.answered.title });
    const items = within(list).getAllByRole("listitem");
    expect(items.map((i) => i.textContent)).toEqual([
      expect.stringContaining("No activity at Bank from 01/01/2026 to 31/01/2026."),
      expect.stringContaining("3 units of Bond fund on 04/05/2026: one transfer to Broker."),
      expect.stringContaining("they arrived at Broker"),
      expect.stringContaining("moved to an account not in tik yet"),
    ]);
    fireEvent.click(within(items[2] as HTMLElement).getByRole("button"));
    await waitFor(() => {
      expect(writes("DELETE").map((c) => c.path)).toEqual(["/api/health/transfers/answers/62"]);
    });
    // Taken back: no longer listed, though the API's list hasn't changed yet.
    await waitFor(() => {
      expect(within(list).getAllByRole("listitem")).toHaveLength(3);
    });
    fireEvent.click(within(items[0] as HTMLElement).getByRole("button"));
    expect(await screen.findByText(s.errors.quiet_period_not_found)).toBeInTheDocument();
    // Only the latest change's error shows.
    state.writes["DELETE /api/health/transfers/answers/60"] = () => [204, null];
    fireEvent.click(within(items[1] as HTMLElement).getByRole("button"));
    await waitFor(() => {
      expect(screen.queryByText(s.errors.quiet_period_not_found)).toBeNull();
    });
    fireEvent.click(screen.getByRole("button", { name: s.answered.hide }));
    expect(screen.queryByRole("list", { name: s.answered.title })).toBeNull();
  });

  it("asks about every unknown action of a held file at once", async () => {
    state.accounts = [account(7, { display_name: "Broker" })];
    state.health = [health(7, { held_imports: 1 })];
    state.imports = [
      staged(
        { id: 5 },
        {
          unknown_actions: [
            { raw_action: "credit", description: null },
            { raw_action: "debit", description: "x" },
          ],
        },
      ),
    ];
    state.writes["PATCH /api/imports/5"] = () => [200, state.imports[0]];
    renderPage();
    const question = await screen.findByRole("article", { name: s.action.kind });
    expect(within(question).getByText(/with 2 actions tik doesn't know/)).toBeInTheDocument();
    const save = within(question).getByRole("button", { name: s.questions.save });
    fireEvent.change(within(question).getByLabelText('Type of "credit"'), {
      target: { value: "INTEREST" },
    });
    expect(save).toBeDisabled();
    fireEvent.change(within(question).getByLabelText('Type of "debit · x"'), {
      target: { value: "FEE_OTHER" },
    });
    fireEvent.change(within(question).getByLabelText('Type of "credit"'), {
      target: { value: "" },
    });
    expect(save).toBeDisabled();
    fireEvent.change(within(question).getByLabelText('Type of "credit"'), {
      target: { value: "INTEREST" },
    });
    fireEvent.click(save);
    await waitFor(() => {
      expect(writes("PATCH")[0]?.body).toEqual({
        mappings: [
          { raw_action: "credit", description: null, type: "INTEREST" },
          { raw_action: "debit", description: "x", type: "FEE_OTHER" },
        ],
      });
    });
  });

  it("offers to discard a file a newer export replaced", async () => {
    state.imports = [staged({ id: 5 })];
    state.writes["POST /api/imports/5/commit"] = () => [409, { code: "replaced_since_staged" }];
    renderPage();
    const card = await screen.findByRole("article", { name: "report.xlsx" });
    fireEvent.click(within(card).getByRole("button", { name: s.import.confirm }));
    expect(await within(card).findByText(s.errors.replaced_since_staged)).toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: s.import.discardReplaced }));
    expect(within(card).getByText(s.import.discardNote)).toBeInTheDocument();
  });

  it("takes back a confirmed arrival, and doesn't list it while the lists refetch", async () => {
    state.accounts = [
      account(1, { display_name: "Sender" }),
      account(2, { display_name: "Broker" }),
    ];
    state.securities = [security(9, "Bond fund")];
    const arrival: Arrival = {
      out_id: 30,
      sender_id: 1,
      account_id: 2,
      accounts: [2],
      security_id: 9,
      quantity: "40",
      value_date: "2026-09-21",
      question: "",
    };
    state.arrivals = [arrival];
    const answer: Answered = {
      out_id: 30,
      kind: "arrival",
      in_id: 31,
      account_id: 2,
      outcome: null,
      security_id: 9,
      quantity: "40",
      value_date: "2026-09-21",
    };
    state.writes["POST /api/health/transfers/arrivals"] = () => {
      state.arrivals = [];
      state.answered = [answer];
      return [204, null];
    };
    // The undo succeeds, but the lists still answer as before it for a while.
    state.writes["DELETE /api/health/transfers/answers/30"] = () => [204, null];
    renderPage();
    const card = await screen.findByRole("article", { name: s.transfer.kind });
    fireEvent.click(within(card).getByRole("button", { name: "Yes, they arrived at Broker" }));
    const change = await within(card).findByRole("button", { name: s.questions.changeAnswer });
    // Shown on the card, so not among the earlier answers.
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: /Your earlier answers/ })).toBeNull();
    });
    fireEvent.click(change);
    await waitFor(() => {
      expect(writes("DELETE").map((c) => c.path)).toEqual(["/api/health/transfers/answers/30"]);
    });
    await waitFor(() => {
      expect(screen.queryByRole("article", { name: s.transfer.kind })).toBeNull();
    });
    expect(screen.queryByRole("button", { name: /Your earlier answers/ })).toBeNull();
  });

  it("counts a held file that has no account yet", async () => {
    state.imports = [
      staged(
        { id: 5, account_id: null },
        { unknown_actions: [{ raw_action: "credit", description: null }], diff: null },
      ),
    ];
    renderPage();
    expect(await screen.findByRole("article", { name: s.action.kind })).toBeInTheDocument();
    expect(await screen.findByText("1 open question")).toBeInTheDocument();
  });

  it("shows a viewer the questions read-only and no dropzone", async () => {
    state.portfolios = [{ id: 1, name: "Second portfolio", locale: "en", role: "view" }];
    state.accounts = [account(7)];
    state.quiet = [
      { account_id: 7, start: "2026-10-01", end: "2026-10-31", last_trade: null, question: "" },
    ];
    state.pairs = [{ out_id: 10, in_id: 11, security_id: 3, quantity: "5", business_days: 3 }];
    state.arrivals = [
      {
        out_id: 12,
        sender_id: 7,
        account_id: 7,
        accounts: [7],
        security_id: 3,
        quantity: "5",
        value_date: "2026-09-01",
        question: "",
      },
    ];
    state.unmatched = [
      {
        out_id: 14,
        sender_id: 7,
        security_id: 3,
        quantity: "2",
        value_date: "2026-09-02",
        question: "",
      },
    ];
    state.imports = [
      staged({ id: 5 }, { unknown_actions: [{ raw_action: "credit", description: null }] }),
    ];
    renderPage();
    expect(await screen.findAllByText(s.questions.managerCanAnswer)).toHaveLength(5);
    expect(screen.getByText(s.viewerNote)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: s.add.pick })).toBeNull();
    expect(screen.queryByRole("button", { name: s.quiet.none })).toBeNull();
  });

  it("lists freshness by account, needing attention first, with what to export", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 10, 15, 12));
    state.accounts = [
      account(1, {
        display_name: "Excellence",
        institution: "excellence",
        account_kind: "brokerage",
      }),
      account(2, { display_name: "Kraken", institution: "kraken", account_kind: "crypto" }),
      account(3, { display_name: "New", institution: "otsar" }),
    ];
    state.health = [
      health(1, {
        status: "fail",
        segments: [{ start: "2024-01-01", end: "2026-08-31" }],
        anchor: null,
        data_as_of: "2026-08-31",
        missing: [{ start: "2025-01-01", end: "2025-03-31" }],
        messages: [
          {
            level: "warning",
            code: "transactions_missing",
            params: { start: "2025-01-01", end: "2025-03-31" },
            text: "transactions missing",
          },
          {
            level: "fail",
            code: "transactions_missing",
            params: { start: "2025-01-01", end: "2025-03-31" },
            text: "transactions missing",
          },
          {
            level: "fail",
            code: "holdings_differ",
            params: {
              security_id: 5,
              security_name: "Fund A",
              date: "2026-08-31",
              units: "3.00000000",
              direction: "more",
            },
            text: "differs",
          },
        ],
      }),
      health(2),
      health(3, { segments: [], anchor: null, start: null, data_as_of: null, due_by: null }),
    ];
    renderPage();
    const region = await screen.findByRole("region", { name: s.freshness.title });
    const rows = await within(region).findAllByRole("row");
    // The header, then "no data" before "incomplete" before "checks pass".
    expect(rows.map((r) => within(r).queryAllByRole("rowheader")[0]?.textContent ?? "")).toEqual([
      "",
      expect.stringContaining("New"),
      expect.stringContaining("Excellence"),
      expect.stringContaining("Kraken"),
    ]);
    expect(screen.getByText("1 of 3 accounts with nothing open")).toBeInTheDocument();
    // Under the badge, the first reason and how many more.
    expect(
      within(region).getByText(/Transactions missing from 01\/01\/2025 to 31\/03\/2025/),
    ).toBeInTheDocument();
    expect(within(region).getByText(/\+1 more/)).toBeInTheDocument();
    const buttons = within(region).getAllByRole("button", { name: s.freshness.whatToExport });
    fireEvent.click(buttons[1] as HTMLElement);
    expect(within(region).getByText("What to download from Excellence:")).toBeInTheDocument();
    expect(
      within(region).getByText(/choose from 01\/09\/2026 to 30\/09\/2026/),
    ).toBeInTheDocument();
    expect(
      within(region).getByText("Missing transactions from 01/01/2025 to 31/03/2025."),
    ).toBeInTheDocument();
    // The note about the holdings, in words, with the security's name; the gap once, above.
    expect(within(region).getByText(/shows 3 more units of/, { exact: false })).toBeInTheDocument();
    expect(within(region).getByRole("button", { name: "Fund A" })).toBeInTheDocument();
    fireEvent.click(within(region).getByRole("button", { name: s.freshness.hideSteps }));
    fireEvent.click(buttons[0] as HTMLElement);
    expect(
      within(region).getByText(/Activity, choose as far back as the site allows/),
    ).toBeInTheDocument();
    fireEvent.click(buttons[2] as HTMLElement);
    expect(within(region).getByText("Kraken is updated by fetching:")).toBeInTheDocument();
  });

  it("says what to do when Excellence can't export a quiet period, and only there", async () => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 10, 15, 12));
    state.accounts = [
      account(1, { display_name: "Excellence", institution: "excellence" }),
      account(2, { display_name: "Otsar", institution: "otsar" }),
      account(3, { display_name: "Spark", institution: "spark" }),
      account(4, { display_name: "Pension", institution: "phoenix" }),
      account(5, { display_name: "Kraken", institution: "kraken", account_kind: "crypto" }),
    ];
    state.health = [1, 2, 3, 4, 5].map((id) => health(id, { data_as_of: "2026-10-31" }));
    renderPage();
    const region = await screen.findByRole("region", { name: s.freshness.title });
    const steps = async (name: string) => {
      const row = (await within(region).findByRole("rowheader", { name: new RegExp(name) }))
        .parentElement as HTMLElement;
      fireEvent.click(within(row).getByRole("button", { name: s.freshness.whatToExport }));
      const items = within(region)
        .getAllByRole("listitem")
        .map((li) => li.textContent);
      fireEvent.click(within(row).getByRole("button", { name: s.freshness.hideSteps }));
      return items;
    };
    // Between the transactions and the holdings report.
    expect(await steps("Excellence")).toEqual([
      expect.stringContaining("Historical transactions, choose from 01/11/2026 to 15/11/2026"),
      s.export.excellence.quiet,
      s.export.excellence.holdings,
      s.export.addAbove,
    ]);
    for (const other of ["Otsar", "Spark", "Pension", "Kraken"]) {
      const items = await steps(other);
      expect(items).toContain(s.export.addAbove);
      expect(items.join(" ")).not.toMatch(/greyed out/);
    }
  });

  it("asks a policy only for its yearly report", async () => {
    state.accounts = [account(1, { display_name: "Policy", institution: "clal" })];
    state.health = [
      health(1, { cadence: "yearly", data_as_of: "2025-12-31", due_by: "2027-04-15" }),
    ];
    renderPage();
    const region = await screen.findByRole("region", { name: s.freshness.title });
    expect(await within(region).findByText(s.cadence.yearly)).toBeInTheDocument();
    expect(within(region).getByText("next by 15/04/2027")).toBeInTheDocument();
    fireEvent.click(within(region).getByRole("button", { name: s.freshness.whatToExport }));
    expect(
      within(region).getByText(/the detailed yearly report \(PDF\) covering from 01\/01\/2026/),
    ).toBeInTheDocument();
    expect(within(region).queryByText(/latest quarterly report/)).toBeNull();
  });

  it("says that a Phoenix policy needs only its yearly report, before one is added", async () => {
    // With no policy report yet, the account counts as a pension fund's: quarterly.
    state.accounts = [account(1, { display_name: "Policy", institution: "phoenix" })];
    state.health = [health(1, { cadence: "quarterly", data_as_of: null })];
    renderPage();
    const region = await screen.findByRole("region", { name: s.freshness.title });
    fireEvent.click(await within(region).findByRole("button", { name: s.freshness.whatToExport }));
    expect(
      within(region).getByText(
        /latest quarterly report.*managers' insurance policy, download only the detailed yearly report/,
      ),
    ).toBeInTheDocument();
  });

  it("shows the expected report when the API gives a cadence", async () => {
    state.accounts = [account(1, { display_name: "Spark" }), account(2, { display_name: "Two" })];
    state.health = [
      health(1, { cadence: "monthly", due_by: "2026-11-10", stale: true }),
      health(2, {
        cadence: "quarterly",
        cadence_is_default: false,
        due_by: "2027-01-15",
        stale: false,
      }),
    ];
    renderPage();
    expect(await screen.findByText(s.freshness.expected)).toBeInTheDocument();
    expect(screen.getByText(s.cadence.setByYou)).toBeInTheDocument();
    expect(screen.getByText("was due by 10/11")).toBeInTheDocument();
    expect(screen.getByText("next by 15/01")).toBeInTheDocument();
    expect(screen.getByText(s.freshness.status.stale)).toBeInTheDocument();
    expect(screen.getByText(s.freshness.status.upToDate)).toBeInTheDocument();
  });

  it("uses cards on a phone, and jumps from a held account to its question", async () => {
    media.phoneWidth = true;
    state.accounts = [account(7, { display_name: "Broker" })];
    state.health = [health(7, { held_imports: 1 })];
    state.imports = [
      staged({ id: 5 }, { unknown_actions: [{ raw_action: "credit", description: null }] }),
    ];
    renderPage();
    const region = await screen.findByRole("region", { name: s.freshness.title });
    expect(within(region).queryByRole("table")).toBeNull();
    expect(await within(region).findByText(s.freshness.status.held)).toBeInTheDocument();
    expect(within(region).getByText(s.freshness.expected)).toBeInTheDocument();
    const question = await screen.findByRole("article", { name: s.action.kind });
    const scroll = vi.fn();
    question.scrollIntoView = scroll;
    fireEvent.click(within(region).getByRole("link", { name: s.freshness.toQuestion }));
    expect(scroll).toHaveBeenCalled();
    expect(document.activeElement).toBe(question);
    // The import card links to the same question.
    const card = screen.getByRole("article", { name: "report.xlsx" });
    fireEvent.click(within(card).getByRole("link", { name: s.freshness.toQuestion }));
    expect(scroll).toHaveBeenCalledTimes(2);
    fireEvent.click(within(region).getByRole("button", { name: s.freshness.whatToExport }));
    expect(within(region).getByText(/Securities → Portfolio/)).toBeInTheDocument();
  });

  describe("the queue of files", () => {
    const requestsTo = (pattern: RegExp) => calls.filter((c) => pattern.test(c.path));

    it("loads a long list in one request, without asking for each file", async () => {
      state.imports = Array.from({ length: 200 }, (_, i) =>
        staged({ id: i + 1, file_name: `s${String(i + 1)}.xlsx` }),
      );
      renderPage();
      expect(
        await screen.findByText("200 files waiting. What they will change:"),
      ).toBeInTheDocument();
      expect(requestsTo(/^\/api\/imports\/\d+$/)).toHaveLength(0);
      expect(requestsTo(/^\/api\/imports\/pending$/)).toHaveLength(1);
    });

    it("shows the queued files as one line and polls until they are read", async () => {
      state.imports = [
        { ...staged({ id: 1 }), status: "queued", preview: null },
        { ...staged({ id: 2 }), status: "processing", preview: null },
        staged({ id: 3, file_name: "done.xlsx" }),
      ];
      const client = renderPage();
      expect(await screen.findByText("Reading your files: 1 of 3 done")).toBeInTheDocument();
      expect(screen.queryByRole("article", { name: "report.xlsx" })).toBeNull();
      const polls = () => requestsTo(/^\/api\/imports\/pending$/).length;
      await waitFor(
        () => {
          expect(polls()).toBeGreaterThan(1);
        },
        { timeout: 6000 },
      );
      // Everything is read: the line goes and the polling stops.
      state.imports = [
        staged({ id: 1 }),
        staged({ id: 2 }),
        staged({ id: 3, file_name: "done.xlsx" }),
      ];
      await waitFor(
        () => {
          expect(screen.queryByText(/Reading your files/)).toBeNull();
        },
        { timeout: 6000 },
      );
      const settled = polls();
      await new Promise((resolve) => setTimeout(resolve, 3500));
      expect(polls()).toBe(settled);
      client.clear();
    }, 20_000);

    it("says once that tik is busy, and asks again only after a pause", async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      try {
        state.writes["GET /api/imports/pending"] = () => [503, {}];
        renderPage();
        expect(await screen.findByText(s.add.busy)).toBeInTheDocument();
        expect(screen.getAllByText(s.add.busy)).toHaveLength(1);
        const asked = () => requestsTo(/^\/api\/imports\/pending$/).length;
        expect(asked()).toBe(1);
        await act(async () => {
          await vi.advanceTimersByTimeAsync(5000);
        });
        expect(asked()).toBe(1);
        await act(async () => {
          await vi.advanceTimersByTimeAsync(6000);
        });
        await waitFor(() => {
          expect(asked()).toBe(2);
        });
      } finally {
        vi.useRealTimers();
      }
    });

    it("reads everything else again when the worker has moved files on, once", async () => {
      state.imports = [{ ...staged({ id: 1, account_id: null }), status: "queued", preview: null }];
      renderPage();
      await screen.findByText("Reading your files: 0 of 1 done");
      const accountReads = () => calls.filter((c) => c.path === "/api/accounts").length;
      const before = accountReads();
      // The worker made the account and staged the file.
      state.accounts = [account(7, { display_name: "Made by worker" })];
      state.imports = [staged({ id: 1 })];
      const card = await screen.findByRole("article", { name: "report.xlsx" }, { timeout: 8000 });
      await within(card).findByText("Made by worker");
      expect(accountReads()).toBeGreaterThan(before);
      // Nothing changes after that: no further reads of the rest.
      const after = accountReads();
      await new Promise((resolve) => setTimeout(resolve, 500));
      expect(accountReads()).toBe(after);
    }, 15_000);

    it("slows the polling down the longer nothing changes", () => {
      expect(pollDelay(1000)).toBe(3000);
      expect(pollDelay(60_000)).toBe(10_000);
      expect(pollDelay(300_000)).toBe(30_000);
    });

    it("words a spreadsheet that is far too large, in an upload's answer and in the queue", async () => {
      expect(he.data.upload.spreadsheet_too_large.length).toBeGreaterThan(10);
      expect(he.data.upload.spreadsheet_too_large).not.toBe(s.upload.spreadsheet_too_large);
      state.imports = [
        {
          ...staged({ id: 4, file_name: "huge.xlsx" }),
          status: "failed",
          preview: null,
          error: { code: "spreadsheet_too_large", message: "", details: {} },
        },
      ];
      state.writes["POST /api/imports"] = () => [
        201,
        [{ file_name: "also-huge.xlsx", staged: null, error: { code: "spreadsheet_too_large" } }],
      ];
      renderPage();
      expect(await screen.findByText("huge.xlsx")).toBeInTheDocument();
      expect(
        screen.getByText(s.upload.spreadsheet_too_large, { exact: false }),
      ).toBeInTheDocument();
      expect(screen.queryByText(s.upload.internal_error, { exact: false })).toBeNull();
      const input = await screen.findByLabelText(s.add.pick);
      fireEvent.change(input, { target: { files: [new File(["x"], "also-huge.xlsx")] } });
      expect(await screen.findByText("also-huge.xlsx")).toBeInTheDocument();
      expect(screen.getAllByText(s.upload.spreadsheet_too_large, { exact: false })).toHaveLength(2);
    });

    it("words an upload that was already imported, with its kept copy restored", async () => {
      expect(he.data.upload.already_imported_restored.length).toBeGreaterThan(10);
      state.writes["POST /api/imports"] = () => [
        201,
        [{ file_name: "again.xlsx", staged: null, error: { code: "already_imported_restored" } }],
      ];
      renderPage();
      const input = await screen.findByLabelText(s.add.pick);
      fireEvent.change(input, { target: { files: [new File(["x"], "again.xlsx")] } });
      expect(
        await screen.findByText(s.upload.already_imported_restored, { exact: false }),
      ).toBeInTheDocument();
    });

    it("lists a file that couldn't be read, from the server, and dismisses it", async () => {
      state.imports = [
        {
          ...staged({ id: 4, file_name: "broken.xls" }),
          status: "failed",
          preview: null,
          error: { code: "unrecognized_file", message: "", details: {} },
        },
      ];
      state.writes["DELETE /api/imports/4"] = () => {
        state.imports = [];
        return [204, null];
      };
      renderPage();
      expect(await screen.findByText("broken.xls")).toBeInTheDocument();
      expect(screen.getByText(s.upload.unrecognized_file, { exact: false })).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: s.add.dismissFailed }));
      await waitFor(() => {
        expect(screen.queryByText("broken.xls")).toBeNull();
      });
      expect(writes("DELETE")).toHaveLength(1);
    });

    it("counts a file whose preview is being recomputed as waiting, not ready", async () => {
      state.imports = [
        staged({ id: 1 }),
        staged({ id: 2 }),
        { ...staged({ id: 3 }), preview_outdated: true },
      ];
      renderPage();
      expect(
        await screen.findByRole("button", { name: "Approve the 2 files that are ready" }),
      ).toBeInTheDocument();
      expect(screen.getByText(/One more file waits for you/)).toBeInTheDocument();
    });

    it("reads held files that have no account from the same list, a request per page only", async () => {
      const unknown = { unknown_actions: [{ raw_action: "credit", description: null }] };
      state.imports = Array.from({ length: 30 }, (_, i) =>
        staged({ id: i + 1, account_id: null }, unknown),
      );
      function Badge() {
        return <output data-testid="open">{String(useOpenQuestions())}</output>;
      }
      renderPage("en", <Badge />);
      await screen.findByText("30 files waiting. What they will change:");
      await waitFor(() => {
        expect(screen.getByTestId("open")).toHaveTextContent("30");
      });
      expect(requestsTo(/^\/api\/imports\/\d+$/)).toHaveLength(0);
      expect(requestsTo(/^\/api\/imports\/pending$/)).toHaveLength(1);
    });
  });

  describe("market data and fetching", () => {
    const job = (over: Partial<Job> = {}): Job => ({
      id: 9,
      kind: "marketdata_refresh",
      status: "succeeded",
      created_at: "2026-11-19T08:00:00Z",
      started_at: "2026-11-19T08:00:01Z",
      finished_at: "2026-11-19T08:00:30Z",
      lines: [],
      results: [],
      error: null,
      import_id: null,
      error_code: null,
      error_names: [],
      saved: false,
      ...over,
    });
    let scrolled = vi.fn();
    const count = (method: string, path: string) =>
      calls.filter((c) => c.method === method && c.path === path).length;

    beforeEach(() => {
      scrolled = vi.fn();
      Element.prototype.scrollIntoView = scrolled;
    });

    const result = (
      code: string,
      params: Record<string, string | number> = {},
      over: Partial<Job["results"][number]> = {},
    ): Job["results"][number] => ({
      security_id: null,
      security_name: null,
      level: "info",
      code,
      params,
      text: `English text of ${code}`,
      ...over,
    });
    const forSecurity = (id: number, name: string, code: string, params = {}, level = "info") =>
      result(code, params, {
        security_id: id,
        security_name: name,
        level: level as "info" | "warning" | "failure",
      });

    it.each([
      [{ count: 180 }, "No new prices · earlier CPI months added"],
      [{ count: 181, up_to: "2026-09" }, "No new prices · CPI updated to 2026-09"],
    ])("says which months of the index were added: %o", async (params, summary) => {
      state.writes["GET /api/marketdata/jobs"] = () => [
        200,
        [job({ results: [result("cpi_new", params)] })],
      ];
      renderPage();
      const region = await screen.findByRole("region", { name: s.refresh.title });
      expect(await within(region).findByText(summary)).toBeInTheDocument();
    });

    it("says when prices were last refreshed, with a translated summary and details", async () => {
      state.writes["GET /api/marketdata/jobs"] = () => [
        200,
        [
          job({
            results: [
              result("cpi_new", { count: 0 }),
              result("fx_new", { currency: "USD", count: 2, approximate: 0 }),
              forSecurity(1, "World ETF", "prices_new", { count: 3, provider: "yahoo" }),
              forSecurity(2, "Idle Fund", "prices_new", { count: 0, provider: "funder" }),
              forSecurity(3, "Other Fund", "prices_new", { count: 0, provider: "funder" }),
            ],
          }),
        ],
      ];
      renderPage();
      const region = await screen.findByRole("region", { name: s.refresh.title });
      expect(await within(region).findByText(/Last refreshed/)).toHaveTextContent(
        s.refresh.succeeded,
      );
      expect(
        within(region).getByText(
          "New prices for 1 security · nothing new for 2 · CPI up to date · 2 new days of exchange rates",
        ),
      ).toBeInTheDocument();
      // Only the security with something new is in the table, by name, count and source.
      const row = within(region).getByRole("row", { name: /World ETF/ });
      expect(row).toHaveTextContent("3");
      expect(row).toHaveTextContent("Yahoo Finance");
      expect(within(region).queryByRole("row", { name: /Idle Fund/ })).toBeNull();
      // Those with nothing new are behind a count, by name.
      expect(within(region).getByText("Nothing new for 2 securities")).toBeInTheDocument();
      expect(within(region).getByText("Idle Fund")).not.toBeVisible();
      expect(within(region).queryByText(/FUNDER/i)).toBeNull(); // never a raw ticker
    });

    it("shows failures and warnings first, worded, with the security's name", async () => {
      state.writes["GET /api/marketdata/jobs"] = () => [
        200,
        [
          job({
            status: "failed",
            results: [
              forSecurity(1, "World ETF", "prices_new", { count: 1, provider: "yahoo" }),
              forSecurity(2, "Bad Fund", "no_ticker", {}, "warning"),
              result("cpi_failed", {}, { level: "failure" }),
              forSecurity(4, "Odd Fund", "no_such_code", {}, "failure"),
            ],
          }),
        ],
      ];
      renderPage();
      const region = await screen.findByRole("region", { name: s.refresh.title });
      const alerts = (await within(region).findAllByRole("alert")).slice(1); // not the headline
      // Failures first (a code with no wording falls back to the English text).
      expect(alerts[0]).toHaveTextContent(en.notes.cpi_failed);
      expect(alerts[1]).toHaveTextContent("Odd Fund");
      expect(alerts[1]).toHaveTextContent("English text of no_such_code");
      expect(alerts[2]).toHaveTextContent("Bad Fund");
      expect(alerts[2]).toHaveTextContent(en.notes.no_ticker);
    });

    it("says when there has been no refresh, and shows a viewer no button", async () => {
      state.portfolios = [{ id: 1, name: "Second portfolio", locale: "en", role: "view" }];
      state.writes["GET /api/marketdata/jobs"] = () => [200, []];
      renderPage();
      const region = await screen.findByRole("region", { name: s.refresh.title });
      expect(await within(region).findByText(s.refresh.never)).toBeInTheDocument();
      expect(within(region).queryByRole("button")).toBeNull();
    });

    it("shows a manager who isn't an admin no refresh button", async () => {
      state.writes["GET /api/marketdata/jobs"] = () => [200, []];
      state.writes["GET /api/me"] = () => [
        200,
        { id: 2, email: "a@b.c", name: "n", locale: "en", is_local: false, is_admin: false },
      ];
      renderPage();
      const region = await screen.findByRole("region", { name: s.refresh.title });
      expect(await within(region).findByText(s.refresh.never)).toBeInTheDocument();
      expect(within(region).queryByRole("button")).toBeNull();
    });

    it("refreshes on a click, follows the job, then refetches the pages", async () => {
      state.writes["GET /api/marketdata/jobs"] = () => [200, []];
      state.writes["POST /api/marketdata/refresh"] = () => [
        202,
        job({ id: 11, status: "pending", started_at: null, finished_at: null }),
      ];
      let polls = 0;
      state.writes["GET /api/marketdata/jobs/11"] = () => {
        polls += 1;
        return [
          200,
          polls < 2
            ? job({ id: 11, status: "running", finished_at: null })
            : job({
                id: 11,
                results: [result("fx_new", { currency: "USD", count: 2, approximate: 0 })],
              }),
        ];
      };
      renderPage();
      const button = await screen.findByRole("button", { name: s.refresh.button });
      await screen.findByText(s.refresh.never);
      const before = count("GET", "/api/accounts");
      fireEvent.click(button);
      expect(await screen.findByRole("button", { name: s.refresh.running })).toBeDisabled();
      expect(
        await screen.findByText(
          "No new prices · 2 new days of exchange rates",
          {},
          { timeout: 5000 },
        ),
      ).toBeInTheDocument();
      expect(screen.getByRole("button", { name: s.refresh.button })).toBeEnabled();
      await waitFor(() => {
        expect(count("GET", "/api/accounts")).toBeGreaterThan(before);
      });
    });

    it("follows a refresh already running at start, and shows a failed one", async () => {
      state.writes["GET /api/marketdata/jobs"] = () => [
        200,
        [job({ id: 3, status: "running", finished_at: null })],
      ];
      state.writes["GET /api/marketdata/jobs/3"] = () => [
        200,
        job({
          id: 3,
          status: "failed",
          error: "some sources failed; see the lines",
          error_code: "refresh_partial",
        }),
      ];
      renderPage();
      expect(await screen.findByText(s.refresh.active)).toBeInTheDocument();
      expect(
        await screen.findByText(s.refresh.headline.partial, {}, { timeout: 5000 }),
      ).toBeInTheDocument();
      expect(screen.queryByText(/some sources failed/)).toBeNull(); // never the server's English
    });

    const funds = ["Fund A", "Fund B", "Fund C", "Fund D", "Fund E", "Fund F", "Fund G"];
    const refused = (id: number, name: string) =>
      forSecurity(id, name, "prices_failed", { provider: "funder", reason: "refused" }, "failure");
    const partialJob = () =>
      job({
        status: "failed",
        error: "some sources failed; see the lines",
        error_code: "refresh_partial",
        results: [
          forSecurity(20, "World ETF", "prices_new", { count: 2, provider: "yahoo" }),
          ...funds.map((name, i) => refused(i + 1, name)),
          forSecurity(
            21,
            "Slow ETF",
            "prices_failed",
            { provider: "yahoo", reason: "timeout" },
            "failure",
          ),
          result("cpi_failed", { reason: "unavailable" }, { level: "failure" }),
        ],
      });

    it("shows seven funds refused by one source as one card, with what the user can do", async () => {
      state.writes["GET /api/marketdata/jobs"] = () => [200, [partialJob()]];
      renderPage();
      const region = await screen.findByRole("region", { name: s.refresh.title });
      expect(await within(region).findByText(s.refresh.headline.partial)).toBeInTheDocument();
      const alerts = within(region).getAllByRole("alert");
      const card = alerts.find((a) => a.textContent.includes("Fund A"));
      expect(card).toBeDefined();
      if (!card) return;
      // One card for the seven: the source and the count, two names and "and 5 more".
      expect(card).toHaveTextContent("Couldn't fetch prices from Funder for these 7 securities");
      expect(card).toHaveTextContent("Fund A, Fund B and 5 more");
      expect(card).toHaveTextContent(s.refresh.reason.refused);
      expect(card).not.toHaveTextContent(s.refresh.advice.retry); // a refusal isn't fixed by waiting
      expect(card).toHaveTextContent("add its Maya price file under Add reports");
      expect(alerts.filter((a) => a.textContent.includes("Funder"))).toHaveLength(1);
      expect(within(card).queryByText(/403|HTTP|Forbidden/)).toBeNull();
      fireEvent.click(within(card).getByRole("button", { name: en.analytics.showAll }));
      expect(card).toHaveTextContent("Fund G");
      expect(within(card).getByRole("button", { name: "Fund G" })).toBeInTheDocument(); // a link
      expect(card).toHaveTextContent(s.refresh.advice.funderPrice);
      fireEvent.click(within(card).getByRole("link", { name: "Add reports" }));
      expect(scrolled).toHaveBeenCalled();
      expect(document.activeElement?.id).toBe("add-title"); // focus moves to the section
      // Another source and reason is its own card, which says to try again; the CPI one too.
      const slow = alerts.find((a) => a.textContent.includes("Slow ETF"));
      expect(slow).toHaveTextContent("Yahoo Finance");
      expect(slow).toHaveTextContent(s.refresh.reason.timeout);
      expect(slow).toHaveTextContent(s.refresh.advice.retry);
      expect(slow).not.toHaveTextContent("Maya");
      const cpi = alerts.find((a) => a.textContent.includes(en.notes.cpi_failed));
      expect(cpi).toHaveTextContent(s.refresh.reason.unavailable);
    });

    it("tells a viewer the reasons but none of what only a manager can do", async () => {
      state.portfolios = [{ id: 1, name: "Second portfolio", locale: "en", role: "view" }];
      state.writes["GET /api/marketdata/jobs"] = () => [200, [partialJob()]];
      renderPage();
      const region = await screen.findByRole("region", { name: s.refresh.title });
      const alerts = await within(region).findAllByRole("alert");
      expect(alerts.some((a) => a.textContent.includes(s.refresh.reason.refused))).toBe(true);
      const text = region.textContent;
      for (const advice of Object.values(s.refresh.advice)) expect(text).not.toContain(advice);
      expect(text).not.toContain("Maya price file");
      expect(within(region).queryByRole("link", { name: "Add reports" })).toBeNull();
    });

    it("groups the funds whose expense ratio failed and the currencies whose rates did", async () => {
      state.writes["GET /api/marketdata/jobs"] = () => [
        200,
        [
          job({
            status: "failed",
            error_code: "refresh_partial",
            results: [
              forSecurity(1, "Fund A", "ter_failed", { reason: "timeout" }, "warning"),
              forSecurity(2, "Fund B", "ter_failed", { reason: "timeout" }, "warning"),
              result("fx_failed", { currency: "USD", reason: "refused" }, { level: "failure" }),
              result("fx_failed", { currency: "EUR", reason: "refused" }, { level: "failure" }),
              result(
                "fx_boi_failed",
                { currency: "USD", reason: "unavailable" },
                { level: "warning" },
              ),
            ],
          }),
        ],
      ];
      renderPage();
      const region = await screen.findByRole("region", { name: s.refresh.title });
      const alerts = (await within(region).findAllByRole("alert")).slice(1);
      expect(alerts).toHaveLength(3);
      const funds = alerts.find((a) => a.textContent.includes("Fund A"));
      expect(funds).toHaveTextContent("expense ratio from Yahoo Finance for these 2 funds");
      expect(funds).not.toHaveTextContent(s.refresh.advice.retry); // it says: tried again tomorrow
      const rates = alerts.find((a) => a.textContent.includes("USD, EUR"));
      expect(rates).toHaveTextContent("exchange rates for USD, EUR from Yahoo Finance");
      expect(rates).toHaveTextContent(s.refresh.reason.refused);
      expect(alerts.find((a) => a.textContent.includes("Bank of Israel"))).toHaveTextContent(
        s.refresh.reason.unavailable,
      );
    });

    it("words the same failures in Hebrew, with no English text", async () => {
      state.writes["GET /api/marketdata/jobs"] = () => [200, [partialJob()]];
      renderPage("he");
      const region = await screen.findByRole("region", { name: he.data.refresh.title });
      expect(await within(region).findByText(he.data.refresh.headline.partial)).toBeVisible();
      const card = within(region)
        .getAllByRole("alert")
        .find((a) => a.textContent.includes("Fund A"));
      expect(card).toHaveTextContent("מחירים מ־Funder");
      expect(card).toHaveTextContent("7 ניירות ערך");
      expect(card).toHaveTextContent(he.data.refresh.reason.refused);
      expect(card).toHaveTextContent("הוספת דוחות");
      expect(region.textContent).not.toMatch(/Couldn't|refused|some sources/);
    });

    it("says a refresh that updated nothing, or broke, or was interrupted, in words", async () => {
      const lasts = [
        [job({ status: "failed", error_code: "refresh_failed", error: "x" }), "failed"],
        [
          job({
            status: "failed",
            error_code: "refresh_broke",
            error: "TimeoutError: boom",
          }),
          "broke",
        ],
        [job({ status: "failed", error_code: "interrupted", error: "interrupted" }), "interrupted"],
        [job({ status: "failed", error_code: "launch_failed", error: "launch_failed" }), "unknown"],
      ] as const;
      for (const [last, key] of lasts) {
        state.writes["GET /api/marketdata/jobs"] = () => [200, [last]];
        renderPage();
        const region = await screen.findByRole("region", { name: s.refresh.title });
        expect(await within(region).findByText(s.refresh.headline[key])).toBeInTheDocument();
        expect(region.textContent).not.toMatch(/boom|launch_failed|interrupted$/);
        if (key === "broke") expect(region.textContent).not.toContain(s.refresh.reason.timeout);
        cleanup();
      }
    });

    it("says when the refresh can't start", async () => {
      state.writes["POST /api/marketdata/refresh"] = () => [403, { code: "forbidden" }];
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: s.refresh.button }));
      expect(await screen.findByText(s.errors.forbidden)).toBeInTheDocument();
    });

    function fetchState(institution: "kraken" | "ibkr" | "otsar") {
      state.accounts = [
        account(7, { institution, display_name: "Coins", fetchable: institution !== "otsar" }),
      ];
      state.health = [health(7)];
    }

    it("fetches a Kraken account, stages the file and takes the portfolio to its preview", async () => {
      fetchState("kraken");
      state.writes["POST /api/imports/fetch/kraken"] = () => {
        state.imports = [staged({ id: 5 })];
        return [202, job({ id: 4, kind: "fetch_kraken", status: "pending", import_id: null })];
      };
      state.writes["GET /api/marketdata/jobs/4"] = () => [
        200,
        job({ id: 4, kind: "fetch_kraken", import_id: 5, lines: ["12 entries"] }),
      ];
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "Fetch Coins now" }));
      const card = await screen.findByRole("article", { name: "report.xlsx" }, { timeout: 5000 });
      await waitFor(() => {
        expect(document.activeElement).toBe(card);
      });
      expect(await screen.findByText(s.fetch.done)).toBeInTheDocument();
      expect(scrolled).toHaveBeenCalled();
      expect(writes("POST")[0]?.path).toBe("/api/imports/fetch/kraken");
    });

    it("says when a fetched report was saved at once, with nothing to confirm", async () => {
      fetchState("kraken");
      state.writes["POST /api/imports/fetch/kraken"] = () => [
        200,
        job({ id: 4, kind: "fetch_kraken", import_id: 5, saved: true }),
      ];
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "Fetch Coins now" }));
      expect(await screen.findByText(s.fetch.saved)).toBeInTheDocument();
      expect(screen.queryByText(s.fetch.done)).toBeNull();
      expect(scrolled).not.toHaveBeenCalled();
    });

    it("says when a fetch finds nothing new", async () => {
      fetchState("ibkr");
      state.writes["POST /api/imports/fetch/ibkr"] = () => [
        200,
        job({ id: 4, kind: "fetch_ibkr", status: "succeeded" }),
      ];
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "Fetch Coins now" }));
      expect(await screen.findByText(s.fetch.nothingNew)).toBeInTheDocument();
    });

    it("names the variables to set when the keys are missing, and shows other failures", async () => {
      fetchState("kraken");
      state.writes["POST /api/imports/fetch/kraken"] = () => [
        200,
        job({
          id: 4,
          kind: "fetch_kraken",
          status: "failed",
          error: "set the keys",
          error_code: "keys_missing",
          error_names: ["KRAKEN_API_KEY", "KRAKEN_PRIVATE_KEY"],
        }),
      ];
      renderPage();
      fireEvent.click(await screen.findByRole("button", { name: "Fetch Coins now" }));
      expect(await screen.findByText(/KRAKEN_API_KEY, KRAKEN_PRIVATE_KEY/)).toBeInTheDocument();
      state.writes["POST /api/imports/fetch/kraken"] = () => [
        200,
        job({
          id: 5,
          kind: "fetch_kraken",
          status: "failed",
          error: "Kraken: refused",
          error_code: "fetch_failed",
        }),
      ];
      fireEvent.click(screen.getByRole("button", { name: "Fetch Coins now" }));
      expect(await screen.findByText("Kraken: refused")).toBeInTheDocument();
      state.writes["POST /api/imports/fetch/kraken"] = () => [409, { code: "fetch_busy" }];
      fireEvent.click(screen.getByRole("button", { name: "Fetch Coins now" }));
      expect(await screen.findByText(s.errors.fetch_busy)).toBeInTheDocument();
    });

    it("words a refused connection and a rejected token, with where to replace it", async () => {
      fetchState("ibkr");
      const failing = (error_code: string, error_names: string[] = []) => {
        state.writes["POST /api/imports/fetch/ibkr"] = () => [
          200,
          job({
            id: 4,
            kind: "fetch_ibkr",
            status: "failed",
            error: "IBKR's own words",
            error_code,
            error_names,
          }),
        ];
        fireEvent.click(screen.getByRole("button", { name: "Fetch Coins now" }));
      };
      renderPage();
      await screen.findByRole("button", { name: "Fetch Coins now" });
      failing("fetch_refused");
      expect(await screen.findByText(s.fetch.fetch_refused)).toBeInTheDocument();
      for (const code of ["token_expired", "token_invalid", "token_ip"] as const) {
        failing(code);
        expect(await screen.findByText(s.fetch[code], { exact: false })).toBeInTheDocument();
        expect(screen.getByRole("link", { name: s.fetch.toSettings })).toHaveAttribute(
          "href",
          "#/settings",
        );
      }
      failing("token_expired", ["IBKR_FLEX_TOKEN"]);
      expect(await screen.findByText(/IBKR_FLEX_TOKEN/)).toBeInTheDocument();
      expect(screen.queryByRole("link", { name: s.fetch.toSettings })).toBeNull();
      expect(screen.queryByText("IBKR's own words")).toBeNull();
    });

    it("offers no fetch for a file account, nor to a viewer", async () => {
      fetchState("otsar");
      renderPage();
      await screen.findByText("Coins");
      expect(screen.queryByRole("button", { name: s.fetch.button })).toBeNull();
      expect(screen.queryByRole("button", { name: /Fetch/ })).toBeNull();
    });

    it("offers no fetch for an account no fetched report was imported into", async () => {
      fetchState("kraken");
      state.accounts = [account(7, { institution: "kraken", display_name: "Coins" })];
      renderPage();
      await screen.findByText("Coins");
      expect(screen.queryByRole("button", { name: /Fetch/ })).toBeNull();
    });

    describe("connecting a source", () => {
      const KRAKEN = { source: "kraken" as const, connectable: true, account_id: null };
      const IBKR = { source: "ibkr" as const, connectable: false, account_id: null };

      it("offers Connect only for a configured source with no fetched account", async () => {
        state.fetchSources = [KRAKEN, { ...IBKR, connectable: true, account_id: 9 }];
        renderPage();
        expect(await screen.findByRole("button", { name: "Connect Kraken" })).toBeInTheDocument();
        expect(screen.queryByRole("button", { name: /Connect Interactive/ })).toBeNull();
      });

      it("shows nothing for a source that isn't set up", async () => {
        state.fetchSources = [KRAKEN, IBKR];
        renderPage();
        await screen.findByRole("button", { name: "Connect Kraken" });
        expect(screen.queryByRole("button", { name: /Connect Interactive/ })).toBeNull();
        expect(screen.queryByText(/\.env/)).toBeNull();
      });

      it("starts the fetch and takes the portfolio to the staged file", async () => {
        state.fetchSources = [KRAKEN];
        state.writes["POST /api/imports/fetch/kraken"] = () => {
          state.imports = [staged({ id: 5 })];
          return [202, job({ id: 4, kind: "fetch_kraken", status: "pending", import_id: null })];
        };
        state.writes["GET /api/marketdata/jobs/4"] = () => [
          200,
          job({ id: 4, kind: "fetch_kraken", import_id: 5 }),
        ];
        renderPage();
        fireEvent.click(await screen.findByRole("button", { name: "Connect Kraken" }));
        await screen.findByRole("article", { name: "report.xlsx" }, { timeout: 5000 });
        expect(writes("POST")[0]?.path).toBe("/api/imports/fetch/kraken");
        expect(await screen.findByText(s.fetch.done)).toBeInTheDocument();
      });

      it("says so when the account was connected elsewhere and the report is saved", async () => {
        state.fetchSources = [KRAKEN];
        state.writes["POST /api/imports/fetch/kraken"] = () => [
          200,
          job({ id: 4, kind: "fetch_kraken", import_id: 5, saved: true }),
        ];
        renderPage();
        fireEvent.click(await screen.findByRole("button", { name: "Connect Kraken" }));
        expect(await screen.findByText(s.fetch.saved)).toBeInTheDocument();
        expect(scrolled).not.toHaveBeenCalled();
      });

      it("waits while a file of that source is staged for confirmation", async () => {
        state.fetchSources = [KRAKEN];
        state.imports = [staged({ id: 5, institution: "kraken" })];
        renderPage();
        await screen.findByRole("article", { name: "report.xlsx" });
        expect(screen.queryByRole("button", { name: "Connect Kraken" })).toBeNull();
      });

      it("is hidden from a viewer", async () => {
        state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
        state.fetchSources = [KRAKEN];
        renderPage();
        await screen.findByText(s.viewerNote);
        expect(screen.queryByRole("button", { name: /Connect/ })).toBeNull();
      });

      it("is worded in Hebrew too", () => {
        expect(he.data.connect.button).toContain("{{source}}");
        expect(en.data.connect.button).toContain("{{source}}");
      });
    });

    it("ends a followed job the server says was interrupted", async () => {
      state.writes["GET /api/marketdata/jobs"] = () => [
        200,
        [job({ id: 3, status: "running", finished_at: null })],
      ];
      state.writes["GET /api/marketdata/jobs/3"] = () => [
        200,
        job({ id: 3, status: "failed", error: "interrupted", error_code: "interrupted" }),
      ];
      renderPage();
      expect(await screen.findByText(s.refresh.active)).toBeInTheDocument();
      expect(
        await screen.findByText(s.refresh.headline.interrupted, {}, { timeout: 5000 }),
      ).toBeInTheDocument();
      expect(await screen.findByRole("button", { name: s.refresh.button })).toBeEnabled();
    });

    it("offers no fetch to a viewer", async () => {
      fetchState("kraken");
      state.portfolios = [{ id: 1, name: "Second portfolio", locale: "en", role: "view" }];
      renderPage();
      await screen.findByText("Coins");
      expect(screen.queryByRole("button", { name: /Fetch/ })).toBeNull();
    });
  });

  describe("a security whose currency is unknown", () => {
    const admin = (over: object = {}) => {
      state.writes["GET /api/me"] = () => [200, { ...NOT_ADMIN, is_admin: true, ...over }];
    };
    /** The open questions of every portfolio, as the administrator gets them. */
    const asked = (...questions: { security_id: number; name: string }[]) => {
      const listed = questions.map((q) => ({ ...q, display_names: { he: q.name, en: q.name } }));
      state.writes["GET /api/admin/currency-questions"] = () => [200, listed];
      state.writes["GET /api/admin/security-questions"] = () => [200, facts];
      state.writes["GET /api/admin/suggestions"] = () => [200, suggested];
    };
    let suggested: components["schemas"]["SuggestionQuestionOut"][] = [];
    let facts: components["schemas"]["SecurityQuestionOut"][] = [];
    beforeEach(() => {
      facts = [];
      suggested = [];
    });

    it("is asked of the administrator, whichever portfolio holds it, saved, and said so", async () => {
      admin();
      asked({ security_id: 40, name: "Global Fund" }); // not in this portfolio's securities
      state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
      state.writes["POST /api/admin/currency-questions/40"] = () => {
        asked();
        return [204, null];
      };
      renderPage();
      const card = await screen.findByRole("article", { name: s.currency.kind });
      expect(within(card).getByText("Global Fund")).toBeInTheDocument();
      expect(card).toHaveTextContent(s.currency.why);
      expect(card).toHaveTextContent(s.currency.anyPortfolio);
      expect(await screen.findByText("1 open question")).toBeInTheDocument();
      const save = within(card).getByRole("button", { name: en.security.currencySave });
      expect(save).toBeDisabled();
      fireEvent.change(within(card).getByRole("combobox"), { target: { value: "USD" } });
      fireEvent.click(save);
      // The question stays on the page as answered, then leaves with the next load.
      expect(await screen.findByText("Global Fund is traded in USD.")).toBeInTheDocument();
      expect(writes("POST")[0]?.body).toEqual({ currency: "USD", replaces: null });
      expect(await screen.findByText(s.questions.noneOpen)).toBeInTheDocument();
      // A wrong pick is corrected on the card, the only place for another portfolio's security.
      fireEvent.click(screen.getByRole("button", { name: s.questions.changeAnswer }));
      fireEvent.change(screen.getByRole("combobox"), { target: { value: "EUR" } });
      fireEvent.click(screen.getByRole("button", { name: en.security.currencySave }));
      expect(await screen.findByText("Global Fund is traded in EUR.")).toBeInTheDocument();
      expect(writes("POST")[1]?.body).toEqual({ currency: "EUR", replaces: "USD" });
      expect(screen.getAllByRole("article", { name: s.currency.kind })).toHaveLength(1);
    });

    it("never looks like no questions when the administrator's can't load", async () => {
      admin();
      state.writes["GET /api/admin/currency-questions"] = () => [500, { code: "internal_error" }];
      renderPage();
      expect(await screen.findByText(s.questions.loadError)).toBeInTheDocument();
      expect(screen.queryByText(s.questions.none)).toBeNull();
    });

    it("says when its currency was set meanwhile, and nothing of other portfolios locally", async () => {
      admin({ is_local: true });
      asked({ security_id: 40, name: "Global Fund" });
      state.writes["POST /api/admin/currency-questions/40"] = () => [
        409,
        { code: "currency_answered", message: "", details: {} },
      ];
      renderPage();
      const card = await screen.findByRole("article", { name: s.currency.kind });
      expect(card).not.toHaveTextContent(s.currency.anyPortfolio);
      fireEvent.change(within(card).getByRole("combobox"), { target: { value: "USD" } });
      fireEvent.click(within(card).getByRole("button", { name: en.security.currencySave }));
      expect(await within(card).findByRole("alert")).toHaveTextContent(
        en.security.errors.currency_answered,
      );
    });

    describe("what people suggest for a shared security", () => {
      type Question = (typeof suggested)[number];
      const value = (text: string, over: object = {}) => ({
        value: text,
        day: null,
        unit: null,
        currency: null,
        ...over,
      });
      const question = (over: Partial<Question> = {}): Question => ({
        id: 3,
        seen: "a token",
        security_id: 40,
        name: "Global Fund",
        display_names: { he: "Global Fund", en: "Global Fund" },
        tase_number: "1111111",
        isin: null,
        symbol: null,
        field: "fee",
        stored: value("0.4"),
        suggested: value("0.5"),
        links: [{ url: "https://fund.example.com/fees", domain: "fund.example.com" }],
        far_from: null,
        status: "waiting",
        previous: null,
        ...over,
      });
      const plain = (text: string | null) => (text ?? "").replace(/[\u2068\u2069]/g, "");
      const url = "/api/admin/suggestions/3";
      const card = () => screen.findByRole("article", { name: s.suggested.kind });

      it("is the administrator's to accept, with its source, and to change back", async () => {
        admin();
        suggested = [question()];
        asked();
        state.writes[`POST ${url}`] = () => {
          suggested = [];
          return [204, null];
        };
        state.writes[`DELETE ${url}/answer`] = () => {
          suggested = [question()];
          return [204, null];
        };
        renderPage();
        const shown = await card();
        expect(plain(shown.textContent)).toContain(
          "Yearly fee of Global Fund: 0.5% is suggested, and tik has 0.4%.",
        );
        const link = within(shown).getByRole("link", { name: "fund.example.com" });
        expect(link).toHaveAttribute("href", "https://fund.example.com/fees");
        expect(link).toHaveAttribute("rel", "noopener noreferrer");
        expect(await screen.findByText("1 open question")).toBeInTheDocument();
        fireEvent.click(within(shown).getByRole("button", { name: s.suggested.accept }));
        await waitFor(() => {
          expect(plain(document.body.textContent)).toContain(
            "Yearly fee of Global Fund is now 0.5%, in every portfolio.",
          );
        });
        expect(writes("POST")[0]?.body).toEqual({ answer: "accept", seen: "a token" });
        fireEvent.click(screen.getByRole("button", { name: s.questions.changeAnswer }));
        expect(await screen.findByRole("button", { name: s.suggested.decline })).toBeEnabled();
      });

      it("is declined, and says when it changed since it was shown", async () => {
        admin();
        suggested = [question({ stored: null })];
        asked();
        let closed = true;
        state.writes[`POST ${url}`] = () =>
          closed ? [409, { code: "question_changed", message: "", details: {} }] : [204, null];
        renderPage();
        const shown = await card();
        expect(plain(shown.textContent)).toContain("and tik has none");
        fireEvent.click(within(shown).getByRole("button", { name: s.suggested.decline }));
        expect(await within(shown).findByRole("alert")).toHaveTextContent(
          s.errors.question_changed,
        );
        closed = false;
        fireEvent.click(within(shown).getByRole("button", { name: s.suggested.decline }));
        await waitFor(() => {
          expect(plain(document.body.textContent)).toContain("Declined: Yearly fee of Global Fund");
        });
        expect(writes("POST")[1]?.body).toEqual({ answer: "decline", seen: "a token" });
      });

      it("warns of a price far from the others, and of a ticker's prices", async () => {
        admin();
        suggested = [
          question({
            field: "price",
            stored: null,
            suggested: value("12.5", { day: "2025-02-03", unit: "agorot", currency: "ILS" }),
            far_from: { date: "2025-02-02", close: "1250", unit: "agorot", currency: "ILS" },
          }),
          question({ id: 4, field: "ticker", stored: value("OLD"), suggested: value("NEW") }),
        ];
        asked();
        renderPage();
        const [price, ticker] = await screen.findAllByRole("article", { name: s.suggested.kind });
        expect(plain(price?.textContent ?? "")).toContain("12.5 agorot");
        expect(plain(price?.textContent ?? "")).toContain("1,250 agorot");
        expect(ticker).toHaveTextContent(en.security.pricesGoUnlessSame);
      });

      it("words the ticker question's other answers", async () => {
        admin();
        const kind = { field: "kind", stored: value("etf"), suggested: value("bond") } as const;
        const none = { field: "no_ticker", stored: null, suggested: value("yes") } as const;
        suggested = [
          question(kind),
          question({ ...none, id: 4 }),
          question({ ...kind, id: 5, status: "accepted", links: [] }),
          question({ ...none, id: 6, status: "accepted", links: [] }),
        ];
        asked();
        renderPage();
        const [bond, noTicker] = await screen.findAllByRole("article", { name: s.suggested.kind });
        expect(plain(bond?.textContent ?? "")).toContain(
          "Kind of Global Fund: Bond is suggested, and tik has ETF.",
        );
        expect(plain(noTicker?.textContent ?? "")).toContain(
          "Someone suggests that Global Fund has no Yahoo ticker.",
        );
        fireEvent.click(await screen.findByRole("button", { name: "Your earlier answers (2)" }));
        const list = plain(screen.getByRole("list", { name: s.answered.title }).textContent);
        expect(list).toContain("Kind of Global Fund is now Bond");
        expect(list).toContain("Yahoo ticker of Global Fund is now none");
      });

      it("lists earlier answers, each of which can be changed back", async () => {
        admin();
        suggested = [
          question({ status: "accepted", links: [] }),
          question({
            id: 4,
            status: "declined",
            field: "asset_class",
            suggested: value("guaranteed_bonds"),
            links: [],
          }),
        ];
        asked();
        state.writes[`DELETE ${url}/answer`] = () => [
          409,
          { code: "cannot_undo", message: "", details: {} },
        ];
        renderPage();
        fireEvent.click(await screen.findByRole("button", { name: "Your earlier answers (2)" }));
        const list = screen.getByRole("list", { name: s.answered.title });
        expect(plain(list.textContent)).toContain("Yearly fee of Global Fund is now 0.5%");
        expect(plain(list.textContent)).toContain(en.suggestions.guaranteedBonds);
        const [first] = within(list).getAllByRole("button", { name: s.questions.changeAnswer });
        if (first) fireEvent.click(first);
        expect(await screen.findByText(s.errors.cannot_undo)).toBeInTheDocument();
      });

      it("shows its source on the card of a report that says the same", async () => {
        admin();
        facts = [
          {
            ...question(),
            field: "currency",
            stored: "ILS",
            reported: "USD",
            merge: null,
            status: "pending",
            previous: null,
            settles_kind: null,
          },
        ];
        asked();
        renderPage();
        const shown = await screen.findByRole("article", { name: s.sharedSecurity.kind });
        expect(shown).toHaveTextContent(s.sharedSecurity.alsoSuggested);
        expect(within(shown).getByRole("link", { name: "fund.example.com" })).toBeInTheDocument();
      });
    });

    describe("what a report says about a shared security", () => {
      const fact = (over: Partial<(typeof facts)[number]> = {}): (typeof facts)[number] => ({
        id: 7,
        security_id: 40,
        name: "Global Fund",
        display_names: { he: "Global Fund", en: "Global Fund" },
        tase_number: "1111111",
        isin: null,
        symbol: null,
        field: "currency",
        stored: "ILS",
        reported: "USD",
        merge: null,
        status: "pending",
        previous: null,
        settles_kind: null,
        links: [],
        ...over,
      });
      const twin = {
        security_id: 41,
        name: "Twin Fund",
        display_names: { he: "Twin Fund", en: "Twin Fund" },
        tase_number: null,
        symbol: null,
        transactions: 12,
        holdings: 3,
        prices: 40,
        kind: "etf" as const,
        merges_as: null,
      };
      const plain = (text: string | null) => (text ?? "").replace(/[\u2068\u2069]/g, "");
      const url = "/api/admin/security-questions/7";

      it("names the ISIN once when it stands in a missing symbol's place", async () => {
        admin();
        const isin = "IL0011111111";
        facts = [fact({ field: "symbol", stored: null, reported: "FND", isin, symbol: isin })];
        asked();
        renderPage();
        const card = await screen.findByRole("article", { name: s.sharedSecurity.kind });
        expect(within(card).getByText(`1111111 · ${isin}`)).toBeInTheDocument();
      });

      it("is the administrator's to accept, whatever their role, and to change back", async () => {
        admin();
        asked();
        facts = [fact()];
        state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
        state.writes[`POST ${url}`] = () => {
          facts = [fact({ status: "accepted", stored: "USD", previous: "ILS" })];
          return [204, null];
        };
        state.writes[`DELETE ${url}/answer`] = () => {
          facts = [fact()];
          return [204, null];
        };
        renderPage();
        const card = await screen.findByRole("article", { name: s.sharedSecurity.kind });
        expect(plain(card.textContent)).toContain(
          "A report gives the currency of Global Fund as USD, but tik has ILS. Which is right?",
        );
        expect(card).toHaveTextContent("1111111");
        expect(card).toHaveTextContent(s.currency.anyPortfolio);
        expect(await screen.findByText("1 open question")).toBeInTheDocument();
        fireEvent.click(within(card).getByRole("button", { name: /^Use .*USD/ }));
        const done = await within(card).findByRole("status");
        expect(plain(done.textContent)).toContain("The currency of Global Fund is now USD");
        expect(writes("POST")[0]?.body).toEqual({
          answer: "accept",
          stored: "ILS",
          merges_with: null,
          settles_kind: null,
          merges_as: null,
          links: [],
        });
        expect(await screen.findByText(s.questions.noneOpen)).toBeInTheDocument();
        fireEvent.click(within(card).getByRole("button", { name: s.questions.changeAnswer }));
        expect(await screen.findByRole("button", { name: /^Use .*USD/ })).toBeInTheDocument();
        expect(writes("DELETE")).toHaveLength(1);
      });

      it("says a merge can't be undone and what moves, and offers no way back", async () => {
        admin({ is_local: true });
        asked();
        facts = [fact({ field: "isin", stored: null, reported: "IL0011111111", merge: twin })];
        state.writes[`POST ${url}`] = () => {
          facts = [];
          return [204, null];
        };
        renderPage();
        const card = await screen.findByRole("article", { name: s.sharedSecurity.kind });
        expect(plain(card.textContent)).toContain("Global Fund and Twin Fund are the same");
        expect(card).toHaveTextContent(
          "can't be undone. It moves, across all portfolios: transactions 12, holdings 3, stored prices 40",
        );
        expect(card).not.toHaveTextContent(s.currency.anyPortfolio);
        expect(card).not.toHaveTextContent("Once merged"); // both are of one kind
        fireEvent.click(within(card).getByRole("button", { name: s.sharedSecurity.merge }));
        const done = await within(card).findByRole("status");
        expect(plain(done.textContent)).toBe("Global Fund and Twin Fund are now one security.");
        expect(writes("POST")[0]?.body).toMatchObject({ answer: "accept", merges_with: 41 });
      });

      it("names a kind in words, also in the earlier answers", async () => {
        admin();
        asked();
        facts = [fact({ field: "kind", stored: "etf", reported: "bond" })];
        state.writes[`POST ${url}`] = () => {
          facts = [fact({ field: "kind", stored: "bond", reported: "bond", status: "accepted" })];
          return [204, null];
        };
        renderPage();
        const card = await screen.findByRole("article", { name: s.sharedSecurity.kind });
        expect(plain(card.textContent)).toContain(
          "A report gives the kind of Global Fund as Bond, but tik has ETF. Which is right?",
        );
        expect(within(card).getByRole("button", { name: /^Keep .*ETF/ })).toBeInTheDocument();
        fireEvent.click(within(card).getByRole("button", { name: /^Use .*Bond/ }));
        const done = await within(card).findByRole("status");
        expect(plain(done.textContent)).toContain("The kind of Global Fund is now Bond");
        cleanup();
        renderPage();
        fireEvent.click(await screen.findByRole("button", { name: "Your earlier answers (1)" }));
        const list = screen.getByRole("list", { name: s.answered.title });
        expect(plain(list.textContent)).toContain("The kind of Global Fund is now Bond");
      });

      it("says the kind that accepting a currency sets too", async () => {
        admin();
        asked();
        facts = [fact({ settles_kind: "bond" })];
        state.writes[`POST ${url}`] = () => [204, null];
        renderPage();
        const card = await screen.findByRole("article", { name: s.sharedSecurity.kind });
        expect(plain(card.textContent)).toContain(
          "The same report gives its kind as Bond. Using USD sets that too.",
        );
        fireEvent.click(within(card).getByRole("button", { name: /^Use .*USD/ }));
        await within(card).findByRole("status");
        expect(writes("POST")[0]?.body).toMatchObject({ answer: "accept", settles_kind: "bond" });
      });

      it("says the kind that a merge leaves when the two differ", async () => {
        admin();
        asked();
        const merge = { ...twin, merges_as: "bond" as const };
        facts = [fact({ field: "isin", stored: null, reported: "IL0011111111", merge })];
        state.writes[`POST ${url}`] = () => [204, null];
        renderPage();
        const card = await screen.findByRole("article", { name: s.sharedSecurity.kind });
        expect(plain(card.textContent)).toContain(
          "tik has Global Fund as Bond and Twin Fund as ETF. Once merged, the kind is Bond in every portfolio.",
        );
        fireEvent.click(within(card).getByRole("button", { name: s.sharedSecurity.merge }));
        await within(card).findByRole("status");
        expect(writes("POST")[0]?.body).toMatchObject({ answer: "accept", merges_as: "bond" });
      });

      it("keeps two securities apart", async () => {
        admin();
        asked();
        facts = [fact({ field: "isin", stored: null, reported: "IL0011111111", merge: twin })];
        state.writes[`POST ${url}`] = () => {
          facts = [];
          return [204, null];
        };
        renderPage();
        fireEvent.click(await screen.findByRole("button", { name: s.sharedSecurity.keepApart }));
        expect(await screen.findByText(/stay two securities/)).toBeInTheDocument();
        expect(writes("POST")[0]?.body).toMatchObject({ answer: "keep", merges_with: 41 });
        expect(screen.getByRole("button", { name: s.questions.changeAnswer })).toBeInTheDocument();
      });

      it("says when the question closed meanwhile", async () => {
        admin();
        asked();
        facts = [fact({ field: "symbol", stored: null, reported: "FND" })];
        state.writes[`POST ${url}`] = () => [
          409,
          { code: "question_closed", message: "", details: {} },
        ];
        renderPage();
        const keep = await screen.findByRole("button", { name: s.sharedSecurity.keepUnknown });
        fireEvent.click(keep);
        expect(await screen.findByText(s.errors.question_closed)).toBeInTheDocument();
      });

      it("lists earlier answers, each of which can be changed back", async () => {
        admin();
        asked();
        facts = [
          fact({ status: "accepted", stored: "USD", previous: "ILS", settles_kind: "bond" }),
          fact({ id: 8, status: "kept" }),
          fact({ id: 9, status: "kept", field: "symbol", stored: null, reported: "FND" }),
        ];
        state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
        state.writes[`DELETE ${url}/answer`] = () => [
          409,
          { code: "cannot_undo", message: "", details: {} },
        ];
        renderPage();
        fireEvent.click(await screen.findByRole("button", { name: "Your earlier answers (3)" }));
        const rows = within(screen.getByRole("list", { name: s.answered.title })).getAllByRole(
          "listitem",
        );
        expect(rows.map((r) => plain(r.textContent))).toEqual([
          expect.stringMatching(/is now USD.*also takes back its kind, Bond\./),
          expect.stringContaining("Reports that say USD won't ask again"),
          expect.stringContaining("FND isn't the symbol of Global Fund"),
        ]);
        const first = within(rows[0] as HTMLElement).getByRole("button");
        fireEvent.click(first);
        expect(await screen.findByText(s.errors.cannot_undo)).toBeInTheDocument();
        state.writes[`DELETE ${url}/answer`] = () => [204, null];
        fireEvent.click(first);
        await waitFor(() => {
          expect(screen.getByRole("button", { name: /earlier answers$/ })).toBeInTheDocument();
          expect(
            within(screen.getByRole("list", { name: s.answered.title })).getAllByRole("listitem"),
          ).toHaveLength(2);
        });
      });

      it("never looks like no questions when they can't load", async () => {
        admin();
        asked();
        state.writes["GET /api/admin/security-questions"] = () => [500, { code: "internal_error" }];
        renderPage();
        expect(await screen.findByText(s.questions.loadError)).toBeInTheDocument();
      });

      const checked = () => {
        state.accounts = [account(1)];
        state.health = [
          health(1, {
            status: "warning",
            messages: [
              {
                level: "warning",
                code: "security_checked",
                params: {
                  security_id: 40,
                  security_name: "Global Fund",
                  field: "currency",
                  value: "USD",
                },
                text: "x",
              },
            ],
          }),
        ];
      };

      it("shows the importer that it is being checked, with nothing to answer", async () => {
        state.writes["GET /api/me"] = () => [200, NOT_ADMIN];
        checked();
        renderPage();
        const region = await screen.findByRole("region", { name: s.freshness.title });
        expect(
          await within(region).findByText("The currency of 1 security is being checked"),
        ).toBeInTheDocument();
        expect(within(region).queryByRole("link", { name: s.freshness.toQuestion })).toBeNull();
        fireEvent.click(within(region).getByRole("button", { name: s.freshness.whatToExport }));
        expect(region).toHaveTextContent("gives the currency of Global Fund as USD");
        expect(region).toHaveTextContent("the administrator is asked");
        expect(screen.queryByRole("article", { name: s.sharedSecurity.kind })).toBeNull();
      });

      it("links the administrator's own account to the question", async () => {
        admin();
        asked();
        facts = [fact()];
        checked();
        renderPage();
        const region = await screen.findByRole("region", { name: s.freshness.title });
        const link = await within(region).findByRole("link", { name: s.freshness.toQuestion });
        expect(link).toHaveAttribute("href", "#q-security-7");
      });
    });

    const incomplete = () => {
      state.accounts = [account(1, { display_name: "Excellence", institution: "excellence" })];
      state.securities = [{ ...security(40, "Global Fund"), currency: null }];
      state.health = [
        health(1, {
          status: "warning",
          messages: [
            {
              level: "warning",
              code: "currency_unknown",
              params: { security_id: 40, security_name: "Global Fund" },
              text: "its currency isn't known",
            },
          ],
        }),
      ];
    };

    it("isn't a question to a manager who isn't the administrator", async () => {
      state.writes["GET /api/me"] = () => [200, NOT_ADMIN];
      incomplete();
      renderPage();
      const region = await screen.findByRole("region", { name: s.freshness.title });
      expect(await within(region).findByText("1 security has no currency")).toBeInTheDocument();
      expect(await screen.findByText(s.questions.none)).toBeInTheDocument();
      expect(await screen.findByText(s.questions.noneOpen)).toBeInTheDocument();
      expect(screen.queryByRole("article", { name: s.currency.kind })).toBeNull();
      expect(within(region).queryByRole("link", { name: s.freshness.toQuestion })).toBeNull();
      expect(calls.some((c) => c.path.startsWith("/api/admin/"))).toBe(false);
      // The account's note says who is asked instead of where to set it.
      fireEvent.click(within(region).getByRole("button", { name: s.freshness.whatToExport }));
      expect(region).toHaveTextContent("The administrator is asked about it");
      expect(region).not.toHaveTextContent("Answer the question about it");
    });

    it("explains an Incomplete account, and points the administrator to the question", async () => {
      admin();
      asked({ security_id: 40, name: "Global Fund" });
      incomplete();
      renderPage();
      const region = await screen.findByRole("region", { name: s.freshness.title });
      expect(await within(region).findByText("1 security has no currency")).toBeInTheDocument();
      const link = await within(region).findByRole("link", { name: s.freshness.toQuestion });
      expect(link).toHaveAttribute("href", "#q-currency-40");
    });
  });
});

function gap(over: Partial<PriceGap> = {}): PriceGap {
  return {
    security_id: 4,
    name: "Money fund",
    tase_number: "7654321",
    days: 65,
    first: "2024-01-16",
    last: "2024-03-20",
    range_start: "2024-01-09",
    range_end: "2024-03-27",
    site: "maya",
    url: "https://maya.tase.co.il/he/funds/mutual-funds/7654321/historical-data?period=4&fromDate=2024-01-08T22:00:00.000Z&toDate=2024-03-26T21:00:00.000Z",
    money_market: false,
    missing: 0,
    missing_first: null,
    missing_last: null,
    cuts: [],
    ...over,
  };
}

function priceFile(over: Partial<PriceFile> = {}): PriceFile {
  return {
    key: "a".repeat(64),
    source: "maya_file",
    title: null,
    security_id: 4,
    name: "Money fund",
    tase_number: "7654321",
    first: "2024-03-01",
    last: "2024-03-14",
    rows: 10,
    new_days: 10,
    already_stored: 0,
    agreeing_days: 4,
    mismatches: 0,
    first_mismatch: null,
    ...over,
  };
}

function pricesUpload(prices: PriceFile): [number, unknown] {
  return [201, [{ file_name: "prices.csv", kind: "prices", staged: null, error: null, prices }]];
}

describe("what is missing from the figures", () => {
  const items: MissingData[] = [
    {
      account_id: 1,
      fix: "price",
      restores_from: null,
      note: {
        code: "history_from_price",
        params: {
          account: "Bank A",
          date: "2024-03-21",
          security_id: 12,
          security_name: "Gone share",
        },
        text: "x",
      },
    },
    {
      account_id: 1,
      fix: "price_file",
      restores_from: null,
      note: {
        code: "no_price_held",
        params: {
          account: "Bank A",
          security_id: 13,
          security_name: "Old fund",
          start: "2023-05-01",
          end: "2023-06-01",
        },
        text: "x",
      },
    },
    {
      account_id: 2,
      fix: "rate",
      restores_from: null,
      note: {
        code: "history_from_rate",
        params: { account: "Bank B", date: "2024-02-02", currency: "USD" },
        text: "x",
      },
    },
    {
      account_id: 2,
      fix: "statement",
      restores_from: null,
      note: {
        code: "statements_gap",
        params: { account: "Bank B", start: "2022-01-31", end: "2022-09-30" },
        text: "x",
      },
    },
    {
      account_id: 3,
      fix: null,
      restores_from: null,
      note: { code: "history_from", params: { account: "Bank C", date: "2024-01-05" }, text: "x" },
    },
  ];

  it("says a rate found behind a missing price with no start day of its own", async () => {
    state.missing = [
      ...items.slice(0, 1),
      {
        account_id: 1,
        fix: "rate",
        restores_from: null,
        note: {
          code: "no_rate_before",
          params: { account: "Bank A", date: "2024-06-01", currency: "USD" },
          text: "x",
        },
      },
    ];
    renderPage();
    const region = await screen.findByRole("region", { name: s.missing.title });
    const rows = within(region).getAllByRole("listitem");
    expect(rows[1]).toHaveTextContent(
      "Bank A: There is also no USD exchange rate before 01/06/2024.",
    );
    expect(rows[1]).toHaveTextContent(s.missing.fix.rate);
    expect(within(region).getAllByText(/history counts from/)).toHaveLength(1);
  });

  it("says a currency with no rate at all without a day", async () => {
    state.missing = [
      ...items.slice(0, 1),
      {
        account_id: 1,
        fix: "rate",
        restores_from: null,
        note: {
          code: "no_rate_at_all",
          params: { account: "Bank A", currency: "EUR" },
          text: "x",
        },
      },
      {
        account_id: 1,
        fix: "rate",
        restores_from: null,
        note: {
          code: "statement_no_rate_at_all",
          params: { account: "Bank A", date: "2023-11-30", currency: "GBP" },
          text: "x",
        },
      },
    ];
    renderPage();
    const region = await screen.findByRole("region", { name: s.missing.title });
    const rows = within(region).getAllByRole("listitem");
    expect(rows[1]).toHaveTextContent("Bank A: There is no EUR exchange rate at all.");
    expect(rows[1]).toHaveTextContent(s.missing.fix.rate);
    expect(rows[2]).toHaveTextContent(
      "Bank A: Its monthly statements up to 30/11/2023 don't count: there is no GBP exchange rate at all.",
    );
    expect(rows[2]).toHaveTextContent(s.missing.fix.rate);
  });

  it("names each cause with what would bring the days back", async () => {
    state.missing = items;
    renderPage();
    const region = await screen.findByRole("region", { name: s.missing.title });
    const rows = within(region).getAllByRole("listitem");
    expect(rows).toHaveLength(5);
    expect(rows[0]).toHaveTextContent(
      "Bank A: Its history counts from 21/03/2024, because Gone share, which it held before then, has no price for that time",
    );
    expect(rows[0]).toHaveTextContent(s.missing.fix.price);
    expect(within(region).getByRole("button", { name: "Gone share" })).toBeInTheDocument();
    expect(rows[1]).toHaveTextContent(
      "Bank A: Old fund has no price at all on the days it was held, from 01/05/2023 to 01/06/2023.",
    );
    expect(rows[1]).toHaveTextContent(s.missing.fix.price_file);
    expect(rows[2]).toHaveTextContent("there is no USD exchange rate before then");
    expect(rows[2]).toHaveTextContent(s.missing.fix.rate);
    expect(rows[3]).toHaveTextContent(s.missing.fix.statement);
    expect(rows[4]).toHaveTextContent("Bank C: Its history counts from 05/01/2024");
    expect(rows[4]).not.toHaveTextContent("To bring the days back");
  });

  it("points someone who isn't the administrator to them, for prices and rates", async () => {
    state.missing = items;
    state.writes["GET /api/me"] = () => [
      200,
      { id: 2, email: "a@b.c", name: "n", locale: "en", is_local: false, is_admin: false },
    ];
    renderPage();
    const region = await screen.findByRole("region", { name: s.missing.title });
    const rows = within(region).getAllByRole("listitem");
    await waitFor(() => {
      expect(rows[0]).toHaveTextContent(s.missing.fix.admin);
    });
    expect(rows[1]).toHaveTextContent(s.missing.fix.admin);
    expect(rows[2]).toHaveTextContent(s.missing.fix.adminRate);
    expect(rows[3]).toHaveTextContent(s.missing.fix.statement);
  });

  it("is there for a viewer without what to do, and not at all with nothing missing", async () => {
    state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
    state.missing = items.slice(0, 1);
    renderPage();
    const region = await screen.findByRole("region", { name: s.missing.title });
    expect(region).toHaveTextContent("Gone share");
    expect(region).not.toHaveTextContent("To bring the days back");
    cleanup();
    state.missing = [];
    renderPage();
    await screen.findByText(s.questions.none);
    expect(screen.queryByText(s.missing.title)).not.toBeInTheDocument();
  });
});

describe("before a rebuild", () => {
  it("names the missing files and the securities a rebuild would merge, and is quiet otherwise", async () => {
    renderPage();
    await screen.findByText(s.questions.none);
    expect(screen.queryByText(s.rebuildNotes.title)).not.toBeInTheDocument();
    cleanup();
    state.rebuildNotes = [
      {
        level: "warning",
        code: "raw_file_missing",
        params: { file: "march.xlsx", account: "Otsar savings" },
        text: "x",
      },
      {
        level: "warning",
        code: "price_file_missing",
        params: { security_id: 7, security_name: "Money fund" },
        text: "x",
      },
      {
        level: "info",
        code: "same_symbol_merge",
        params: {
          security_id: 8,
          security_name: "Zed token",
          other_name: "Zed (USD)",
          symbol: "ZZZ",
        },
        text: "x",
      },
      { level: "warning", code: "brand_new_code", params: {}, text: "English fallback" },
    ];
    renderPage();
    expect(await screen.findByText(s.rebuildNotes.title)).toBeInTheDocument();
    const list = screen.getByRole("region", { name: s.rebuildNotes.title });
    expect(list).toHaveTextContent("The report file march.xlsx (Otsar savings) is missing");
    expect(list).toHaveTextContent("add the same file again on the Data page");
    expect(list).toHaveTextContent("The price file you added for Money fund is missing");
    expect(list).toHaveTextContent("Zed token and Zed (USD) are kept as two securities");
    expect(list).toHaveTextContent("English fallback");
    expect(list).not.toHaveTextContent(/tik (import|rebuild)\b/);
  });
});

describe("a fund's price history from Maya", () => {
  it("is suggested for a fund priced between known prices, with the link", async () => {
    state.priceGaps = [gap()];
    renderPage();
    expect(await screen.findByText(s.prices.sectionTitle)).toBeInTheDocument();
    const card = await screen.findByRole("article", { name: "Money fund" });
    expect(card).toHaveTextContent(
      "Old prices for Money fund (7654321) are estimated between known prices (65 days, 01/2024–03/2024).",
    );
    const link = within(card).getByRole("link", { name: "Open the fund 7654321 on Maya" });
    expect(link).toHaveAttribute("href", state.priceGaps[0]?.url);
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(card).toHaveTextContent("In Maya, choose dates from 09/01/2024 to 27/03/2024.");
  });

  it("says a fund with no price cuts an account's history, and from when the file brings it back", async () => {
    state.priceGaps = [
      gap({
        days: 212,
        missing: 121,
        missing_first: "2024-01-16",
        missing_last: "2024-02-28",
        money_market: true,
        cuts: [
          {
            account_id: 1,
            account: "Bank A",
            history_from: "2024-03-21",
            restores_from: "2023-01-01",
          },
          { account_id: 2, account: "Bank B", history_from: "2024-03-22", restores_from: null },
        ],
      }),
    ];
    renderPage();
    const card = await screen.findByRole("article", { name: "Money fund" });
    expect(card).toHaveTextContent(
      "There is no price for Money fund (7654321) on 121 days it was held (01/2024–02/2024).",
    );
    expect(card).not.toHaveTextContent("estimated between known prices");
    expect(card).not.toHaveTextContent(s.prices.moneyMarket);
    expect(card).toHaveTextContent(
      "the history of Bank A counts only from 21/03/2024. Adding the file brings it back from 01/01/2023.",
    );
    expect(card).toHaveTextContent(
      "the history of Bank B counts only from 22/03/2024. The file is needed to bring back the days before that, but it may not be enough: something else there may be missing too, or need your answer.",
    );
  });

  it("says a money-market fund's file is worth adding but not urgent", async () => {
    state.priceGaps = [gap({ money_market: true })];
    renderPage();
    const card = await screen.findByRole("article", { name: "Money fund" });
    expect(card).toHaveTextContent(s.prices.moneyMarket);
  });

  it("shows nothing when no fund needs it, or to a viewer", async () => {
    renderPage();
    await screen.findByText(s.questions.none);
    expect(screen.queryByText(s.prices.sectionTitle)).not.toBeInTheDocument();
    cleanup();
    state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
    state.priceGaps = [gap()];
    renderPage();
    await screen.findByText(s.viewerNote);
    expect(screen.queryByText(s.prices.sectionTitle)).not.toBeInTheDocument();
  });

  it("uploads from the suggestion, previews the file and saves it", async () => {
    state.priceGaps = [gap()];
    state.writes["POST /api/imports"] = () => pricesUpload(priceFile());
    state.writes[`POST /api/imports/prices/${"a".repeat(64)}/commit`] = () => {
      state.priceGaps = [];
      return [200, priceFile({ estimated_replaced: 30, estimated_left: 12 })];
    };
    renderPage();
    const input = await screen.findByLabelText("Add the price history of Money fund");
    fireEvent.change(input, { target: { files: [new File(["x"], "prices.csv")] } });
    const preview = await screen.findByRole("article", { name: "Prices of Money fund" });
    expect(preview).toHaveTextContent("10 days: 01/03/2024–14/03/2024.");
    expect(preview).toHaveTextContent(
      "Of the days this portfolio needs: 10 new, 0 already saved. 4 of the new days agree",
    );
    fireEvent.click(within(preview).getByRole("button", { name: "Save 10 new days" }));
    const done = await screen.findByText(/Saved 10 new days of Money fund \(7654321\)/);
    // The suggestion is gone once the fund's prices are exact, and the saved note stays.
    await waitFor(() => {
      expect(screen.queryByRole("article", { name: "Money fund" })).not.toBeInTheDocument();
    });
    expect(done).toBeInTheDocument();
    // Part of the gap stays estimated: the note says how many days were replaced and how many remain.
    expect(done).toHaveTextContent("30 days you held it, estimated or with no price until now");
    expect(done).toHaveTextContent("12 days are still estimated: the file doesn't reach them.");
    expect(done).not.toHaveTextContent(s.prices.allExact);
    fireEvent.click(screen.getByRole("button", { name: s.prices.close }));
    await waitFor(() => {
      expect(screen.queryByText(/Saved 10 new days/)).not.toBeInTheDocument();
    });
  });

  it("shows the preview under its own suggestion, focused, with a reading state", async () => {
    state.priceGaps = [gap(), gap({ security_id: 9, name: "Bond fund", tase_number: "111" })];
    let release: () => void = () => undefined;
    hold = new Promise<void>((resolve) => {
      release = resolve;
    });
    state.writes["POST /api/imports"] = () =>
      pricesUpload(priceFile({ first: "2024-01-01", last: "2024-04-30" }));
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    renderPage();
    const input = await screen.findByLabelText("Add the price history of Money fund");
    fireEvent.change(input, { target: { files: [new File(["x"], "prices.csv")] } });
    expect(await screen.findByText("Reading the file…")).toHaveAttribute("role", "status");
    release();
    const preview = await screen.findByRole("article", { name: "Prices of Money fund" });
    const results = screen.getByRole("group", { name: "Result of the file for Money fund" });
    expect(results).toContainElement(preview);
    await waitFor(() => {
      expect(results).toHaveFocus();
    });
    expect(scroll).toHaveBeenCalledWith({ behavior: "smooth", block: "nearest" });
    // Right after its own suggestion, before the next one.
    const articles = screen.getAllByRole("article").map((a) => a.getAttribute("aria-label"));
    expect(articles).toEqual(["Money fund", "Prices of Money fund", "Bond fund"]);
    // The file spans the estimated days: no warning.
    expect(within(preview).queryByRole("alert")).toBeNull();
    expect(screen.queryByText("Reading the file…")).toBeNull();
  });

  it("warns when the file misses the estimated days, or covers only part of them", async () => {
    state.priceGaps = [gap()];
    state.writes["POST /api/imports"] = () =>
      pricesUpload(priceFile({ first: "2026-05-01", last: "2026-11-01" }));
    renderPage();
    const input = await screen.findByLabelText("Add the price history of Money fund");
    fireEvent.change(input, { target: { files: [new File(["x"], "prices.csv")] } });
    const none = await screen.findByRole("article", { name: "Prices of Money fund" });
    expect(within(none).getByRole("alert")).toHaveTextContent(
      "This file doesn't cover the estimated days (16/01/2024–20/03/2024), so it won't make them exact. In Maya, choose dates from 09/01/2024 to 27/03/2024 and download it again.",
    );
    expect(within(none).getByRole("button", { name: /Save/ })).toBeInTheDocument();
    fireEvent.click(within(none).getByRole("button", { name: "Don't save" }));
    state.writes["POST /api/imports"] = () =>
      pricesUpload(priceFile({ key: "b".repeat(64), first: "2024-03-01", last: "2024-06-01" }));
    fireEvent.change(input, { target: { files: [new File(["y"], "prices.csv")] } });
    const part = await screen.findByRole("article", { name: "Prices of Money fund" });
    expect(within(part).getByRole("alert")).toHaveTextContent(
      "This file covers only part of the estimated days: 01/03/2024–20/03/2024 of 16/01/2024–20/03/2024. The rest stays estimated.",
    );
  });

  it("takes the file dropped with the reports and shows its preview", async () => {
    state.writes["POST /api/imports"] = () => pricesUpload(priceFile({ new_days: 1, rows: 1 }));
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "prices.csv")] } });
    const preview = await screen.findByRole("article", { name: "Prices of Money fund" });
    expect(preview).toHaveTextContent("One day: 01/03/2024–14/03/2024.");
    fireEvent.click(within(preview).getByRole("button", { name: "Don't save" }));
    await waitFor(() => {
      expect(screen.queryByRole("article", { name: "Prices of Money fund" })).toBeNull();
    });
    expect(writes("POST")).toHaveLength(1); // nothing was committed
  });

  it("refuses a file that disagrees with stored prices, and one with nothing new", async () => {
    const mismatch = priceFile({
      mismatches: 3,
      first_mismatch: {
        day: "2024-03-04",
        file_price: "10001.23",
        stored_price: "5000",
        stored_unit: "agorot",
        source: "funder",
      },
    });
    state.writes["POST /api/imports"] = () => pricesUpload(mismatch);
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "prices.csv")] } });
    const refused = await screen.findByRole("article", { name: "Prices of Money fund" });
    expect(refused).toHaveTextContent(
      "3 days disagree with prices tik already has, so the file can't be saved. The first, 04/03/2024: the file says 10001.23 agorot and Funder says 5000.",
    );
    expect(within(refused).queryByRole("button", { name: /Save/ })).toBeNull();
    fireEvent.click(within(refused).getByRole("button", { name: s.prices.close }));
    state.writes["POST /api/imports"] = () => pricesUpload(priceFile({ new_days: 0 }));
    fireEvent.change(input, { target: { files: [new File(["y"], "prices.csv")] } });
    expect(await screen.findByText(s.prices.nothingNew)).toBeInTheDocument();
  });

  it("says why a price file can't be used, and when saving it fails", async () => {
    state.writes["POST /api/imports"] = () => [
      201,
      [
        {
          file_name: "prices.csv",
          kind: "prices",
          staged: null,
          prices: null,
          error: {
            code: "maya_invalid",
            message: "line 2: bad date",
            details: { reason: "date", line: 2 },
          },
        },
        {
          file_name: "other.csv",
          kind: "prices",
          staged: null,
          prices: null,
          error: { code: "maya_unknown_fund", message: "no security with number 1", details: {} },
        },
      ],
    ];
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "prices.csv")] } });
    expect(await screen.findByText(s.upload.maya_invalid, { exact: false })).toHaveTextContent(
      "(Line 2: the date isn't valid.)",
    );
    expect(screen.getByText(s.upload.maya_unknown_fund, { exact: false })).toBeInTheDocument();
    state.writes["POST /api/imports"] = () => pricesUpload(priceFile());
    state.writes[`POST /api/imports/prices/${"a".repeat(64)}/commit`] = () => [
      409,
      { code: "price_file_refused", message: "x", details: {} },
    ];
    fireEvent.change(input, { target: { files: [new File(["x"], "again.csv")] } });
    const preview = await screen.findByRole("article", { name: "Prices of Money fund" });
    fireEvent.click(within(preview).getByRole("button", { name: "Save 10 new days" }));
    expect(await screen.findByText(s.errors.price_file_refused)).toBeInTheDocument();
  });

  const ASSUMED = {
    reason: "assumed_currency",
    security_id: 4,
    name: "Money fund",
    currency: "USD",
  };
  const assumedUpload = (): [number, unknown] => [
    201,
    [
      {
        file_name: "prices.csv",
        kind: "prices",
        staged: null,
        prices: null,
        error: { code: "maya_assumed_currency", message: "x", details: ASSUMED },
      },
    ],
  ];

  it.each(["reports", "suggestion"])(
    "links the security whose currency tik only assumed (%s upload)",
    async (where) => {
      state.priceGaps = [gap()];
      state.writes["POST /api/imports"] = assumedUpload;
      renderPage();
      const input = await screen.findByLabelText(
        where === "reports" ? s.add.pick : "Add the price history of Money fund",
      );
      fireEvent.change(input, { target: { files: [new File(["x"], "prices.csv")] } });
      const alert = await screen.findByRole("alert");
      expect(alert).toHaveTextContent(
        "prices.csv: Money fund has this fund's number, but tik assumed it is traded in USD, which may be wrong. If it is this fund, open its details, change its currency to ILS (shekels) and add the file again.",
      );
      fireEvent.click(within(alert).getByRole("button", { name: "Money fund" }));
      expect(await screen.findByRole("dialog", { name: "Money fund" })).toBeInTheDocument();
    },
  );

  it("sends someone who isn't an admin to the administrator for an assumed currency", async () => {
    state.writes["GET /api/me"] = () => [200, NOT_ADMIN];
    state.writes["POST /api/imports"] = assumedUpload;
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "prices.csv")] } });
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "ask the administrator to change its currency to ILS (shekels), and then add the file again.",
    );
  });

  it.each([
    [ASSUMED, "Money fund has this fund's number, but tik assumed it is traded in USD"],
    [
      {
        reason: "mismatch",
        count: 1,
        day: "2024-02-01",
        file: "10000",
        stored: "5",
        source: "funder",
      },
      "On 01/02/2024 the file says 10000 agorot and Funder says 5.",
    ],
    [
      { reason: "fee_mismatch", name: "Money fund", day: "2024-02-01" },
      "The fees of Money fund in this file differ",
    ],
    [
      { reason: "fee_mismatch", security_id: 77, name: "MNY.FND", day: "2024-02-01" },
      "The fees of Official money fund in this file differ", // as its card names it
    ],
  ])("says what disagreed when saving is refused for an earlier day", async (details, text) => {
    state.securities = [
      ...state.securities,
      {
        ...security(77, "MNY.FND"),
        display_names: { he: "קרן כספית", en: "Official money fund" },
      },
    ];
    state.writes["POST /api/imports"] = () => pricesUpload(priceFile());
    state.writes[`POST /api/imports/prices/${"a".repeat(64)}/commit`] = () => [
      409,
      { code: "price_file_refused", message: "x", details },
    ];
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "prices.csv")] } });
    const preview = await screen.findByRole("article", { name: "Prices of Money fund" });
    fireEvent.click(within(preview).getByRole("button", { name: "Save 10 new days" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(text);
  });

  it("says when nothing is left estimated, and words an unknown reason plainly", async () => {
    state.priceGaps = [gap()];
    state.writes["POST /api/imports"] = () => pricesUpload(priceFile());
    state.writes[`POST /api/imports/prices/${"a".repeat(64)}/commit`] = () => [
      200,
      priceFile({ estimated_replaced: 65, estimated_left: 0 }),
    ];
    renderPage();
    const input = await screen.findByLabelText("Add the price history of Money fund");
    fireEvent.change(input, { target: { files: [new File(["x"], "prices.csv")] } });
    const preview = await screen.findByRole("article", { name: "Prices of Money fund" });
    fireEvent.click(within(preview).getByRole("button", { name: "Save 10 new days" }));
    const done = await screen.findByText(/Saved 10 new days of Money fund/);
    expect(done).toHaveTextContent(s.prices.allExact);
    expect(done).not.toHaveTextContent("still estimated");
    state.writes["POST /api/imports"] = () => [
      201,
      [
        {
          file_name: "weird.csv",
          kind: "prices",
          staged: null,
          prices: null,
          error: { code: "maya_invalid", message: "x", details: { reason: "from the future" } },
        },
      ],
    ];
    fireEvent.change(input, { target: { files: [new File(["y"], "weird.csv")] } });
    expect(await screen.findByText(s.prices.invalid.other, { exact: false })).toBeInTheDocument();
  });
});

describe("a bond's price history from TASE's site", () => {
  const bondGap = () => gap({ security_id: 6, name: "Bond A", tase_number: "1199982", site: "tase",
    url: "https://market.tase.co.il/he/market_data/security/1199982/historical_data/eod" }); // prettier-ignore
  const bondFile = (over: Partial<PriceFile> = {}) =>
    priceFile({ source: "tase_file", title: "אגח לדוגמה 0330", security_id: 6, name: "Bond A",
      tase_number: "1199982", ...over }); // prettier-ignore
  const key = "a".repeat(64);
  const asked = (): [number, unknown] => [
    201,
    [
      {
        file_name: "bond.csv",
        kind: "prices",
        staged: null,
        error: null,
        prices: null,
        price_choice: {
          key,
          title: "אגח לדוגמה 0330",
          first: "2024-03-01",
          last: "2024-03-14",
          rows: 10,
          securities: [
            { security_id: 5, name: "Bond B", tase_number: "1199974" },
            { security_id: 6, name: "Bond A", tase_number: "1199982" },
          ],
        },
      },
    ],
  ];
  const add = async (label: string) => {
    const input = await screen.findByLabelText(label);
    fireEvent.change(input, { target: { files: [new File(["x"], "bond.csv")] } });
  };

  it("is suggested with the link to TASE's page, never Maya", async () => {
    state.priceGaps = [bondGap()];
    renderPage();
    const card = await screen.findByRole("article", { name: "Bond A" });
    expect(card).toHaveTextContent("from the Tel Aviv Stock Exchange's site and add it here");
    expect(card).toHaveTextContent("the dates from 09/01/2024 to 27/03/2024");
    expect(card).not.toHaveTextContent("Maya");
    const link = within(card).getByRole("link", { name: "Open 1199982 on the exchange's site" });
    expect(link).toHaveAttribute("href", bondGap().url);
  });

  it("shows what the file calls the bond, and warns when nothing could check it", async () => {
    state.priceGaps = [bondGap()];
    state.writes["POST /api/imports"] = () =>
      pricesUpload(
        bondFile({
          warnings: [
            {
              code: "price_file_unchecked",
              params: { security_id: 6, security_name: "Bond A", title: "אגח לדוגמה 0330" },
              text: "x",
            },
          ],
        }),
      );
    renderPage();
    await add("Add the price history of Bond A");
    const card = await screen.findByRole("article", { name: "Prices of Bond A" });
    expect(card).toHaveTextContent("Bond A (1199982), from the Tel Aviv Stock Exchange");
    expect(card).toHaveTextContent("The file calls it “אגח לדוגמה 0330”.");
    expect(card).toHaveTextContent("it can't tell whether the file is for it");
    expect(card).toHaveTextContent("dates from 09/01/2024 to 27/03/2024 on the exchange's site");
  });

  it("asks which bond the file is for, then saves it for that one", async () => {
    state.priceGaps = [bondGap()];
    state.writes["POST /api/imports"] = asked;
    let refuse = true;
    state.writes[`GET /api/imports/prices/${key}`] = () => {
      if (!refuse) return [200, bondFile()];
      refuse = false;
      return [
        409,
        {
          code: "price_file_refused",
          message: "x",
          details: { reason: "other_security", security_id: 5, name: "Bond B" },
        },
      ];
    };
    state.writes[`POST /api/imports/prices/${key}/commit`] = () => [200, bondFile()];
    renderPage();
    await add("Add the price history of Bond A");
    const question = await screen.findByRole("article", { name: "Which bond is this file for?" });
    const select = within(question).getByLabelText("The bond");
    expect(select).toHaveValue("6"); // the suggestion it was added from
    const next = () => within(question).getByRole("button", { name: "Show the preview" });
    fireEvent.click(next());
    expect(await within(question).findByRole("alert")).toHaveTextContent(
      "This file was already saved as the prices of Bond B.",
    );
    fireEvent.click(next());
    const card = await screen.findByRole("article", { name: "Prices of Bond A" });
    fireEvent.click(within(card).getByRole("button", { name: "Save 10 new days" }));
    expect(await screen.findByText(/Saved 10 new days of Bond A/)).toBeInTheDocument();
    const urls = vi.mocked(fetch).mock.calls.map(([request]) => (request as Request).url);
    // Both previews and the save name the bond.
    expect(urls.filter((u) => u.includes(`${key}?security_id=6`))).toHaveLength(2);
    expect(urls.filter((u) => u.includes(`${key}/commit?security_id=6`))).toHaveLength(1);
  });

  const both = [
    { security_id: 5, name: "Bond B", tase_number: "1199974" },
    { security_id: 6, name: "Bond A", tase_number: "1199982" },
  ];

  it("asks which bond it is when the person says tik found the wrong one", async () => {
    state.priceGaps = [bondGap()];
    state.writes["POST /api/imports"] = () => pricesUpload(bondFile({ possible_securities: both }));
    state.writes[`GET /api/imports/prices/${key}`] = () => [
      200,
      bondFile({ security_id: 5, name: "Bond B", possible_securities: both }),
    ];
    state.writes[`POST /api/imports/prices/${key}/commit`] = () => [
      200,
      bondFile({ security_id: 5, name: "Bond B" }),
    ];
    renderPage();
    await add("Add the price history of Bond A");
    const another = async (name: string) => {
      const card = await screen.findByRole("article", { name: `Prices of ${name}` });
      fireEvent.click(within(card).getByRole("button", { name: s.prices.tase.another }));
      return screen.findByRole("article", { name: s.prices.tase.which });
    };
    let question = await another("Bond A");
    expect(question).toHaveTextContent(s.prices.tase.anotherWhy);
    expect(question).not.toHaveTextContent(s.prices.tase.whichWhy);
    const select = () => within(question).getByLabelText("The bond");
    expect(select()).toHaveValue(""); // never the one just said to be wrong
    const show = () => {
      fireEvent.change(select(), { target: { value: "5" } });
      fireEvent.click(within(question).getByRole("button", { name: s.prices.tase.whichNext }));
    };
    show();
    question = await another("Bond B"); // the answer can be changed too
    expect(select()).toHaveValue("");
    show();
    const card = await screen.findByRole("article", { name: "Prices of Bond B" });
    fireEvent.click(within(card).getByRole("button", { name: "Save 10 new days" }));
    expect(await screen.findByText(/Saved 10 new days of Bond B/)).toBeInTheDocument();
    const urls = vi.mocked(fetch).mock.calls.map(([request]) => (request as Request).url);
    expect(urls.filter((u) => u.includes(`${key}/commit?security_id=5`))).toHaveLength(1);
  });

  it("doesn't offer another bond when there is none", async () => {
    state.writes["POST /api/imports"] = () => pricesUpload(bondFile({ possible_securities: [] }));
    renderPage();
    await add(s.add.pick);
    await screen.findByRole("article", { name: "Prices of Bond A" });
    expect(screen.queryByRole("button", { name: s.prices.tase.another })).not.toBeInTheDocument();
  });

  const savedFile = () => ({
    key,
    security_id: 6,
    name: "Bond A",
    tase_number: "1199982",
    saved_at: "2026-12-20T08:00:00Z",
  });

  it("takes a saved file back once the person has seen what goes", async () => {
    state.savedPriceFiles = [savedFile()];
    state.writes[`GET /api/imports/prices/${key}`] = () => [200, bondFile({ new_days: 0 })];
    let fails = true;
    state.writes[`DELETE /api/imports/prices/${key}`] = () => {
      if (fails) {
        fails = false;
        return [409, { code: "price_file_unreadable", message: "x", details: {} }];
      }
      state.savedPriceFiles = [];
      return [204, null];
    };
    renderPage();
    const region = await screen.findByRole("region", { name: s.prices.savedFiles.title });
    expect(region).toHaveTextContent("Bond A (1199982)");
    expect(region).toHaveTextContent("Saved on 20/12/2026");
    const open = () =>
      fireEvent.click(
        within(region).getByRole("button", { name: "Take back the price file of Bond A" }),
      );
    open();
    expect(await within(region).findByText("The file calls it “אגח לדוגמה 0330”.")).toBeVisible();
    expect(region).toHaveTextContent("10 days: 01/03/2024–14/03/2024.");
    expect(region).toHaveTextContent("Its prices for Bond A are deleted for everyone");
    fireEvent.click(within(region).getByRole("button", { name: s.prices.savedFiles.keep }));
    expect(calls.filter((c) => c.method === "DELETE")).toHaveLength(0);
    open();
    const yes = () => within(region).getByRole("button", { name: s.prices.savedFiles.yes });
    await waitFor(() => {
      expect(yes()).toBeEnabled();
    });
    fireEvent.click(yes());
    expect(await within(region).findByRole("alert")).toHaveTextContent(
      s.errors.price_file_unreadable,
    );
    fireEvent.click(yes());
    expect(await within(region).findByRole("status")).toHaveTextContent(s.prices.savedFiles.done);
    await waitFor(() => {
      expect(within(region).queryByText("Bond A (1199982)")).not.toBeInTheDocument();
    });
  });

  it("can take a file back when its title and days can't be shown", async () => {
    state.savedPriceFiles = [savedFile()];
    state.writes[`GET /api/imports/prices/${key}`] = () => [
      409,
      { code: "price_file_refused", message: "x", details: { reason: "no_bond" } },
    ];
    renderPage();
    fireEvent.click(
      await screen.findByRole("button", { name: "Take back the price file of Bond A" }),
    );
    const yes = screen.getByRole("button", { name: s.prices.savedFiles.yes });
    expect(yes).toBeDisabled(); // until the person has seen what the file is
    expect(screen.getByText(s.prices.reading)).toBeInTheDocument();
    expect(await screen.findByText(s.prices.savedFiles.noDetails)).toBeInTheDocument();
    expect(yes).toBeEnabled();
  });

  it("lists no saved files for someone who isn't an admin", async () => {
    state.writes["GET /api/me"] = () => [200, NOT_ADMIN];
    state.savedPriceFiles = [savedFile()];
    state.priceGaps = [bondGap()];
    renderPage();
    await screen.findByRole("article", { name: "Bond A" });
    await waitFor(() => {
      expect(screen.queryByText(s.prices.savedFiles.title)).not.toBeInTheDocument();
    });
  });

  it("chooses nothing for a file added with the reports, and can be dropped", async () => {
    state.writes["POST /api/imports"] = asked;
    renderPage();
    await add(s.add.pick);
    const question = await screen.findByRole("article", { name: "Which bond is this file for?" });
    const select = within(question).getByLabelText("The bond");
    expect(select).toHaveValue("");
    expect(within(question).getByRole("button", { name: "Show the preview" })).toBeDisabled();
    fireEvent.change(select, { target: { value: "5" } });
    expect(within(question).getByRole("button", { name: "Show the preview" })).toBeEnabled();
    fireEvent.click(within(question).getByRole("button", { name: s.prices.discard }));
    await waitFor(() => {
      expect(screen.queryByText("Which bond is this file for?")).not.toBeInTheDocument();
    });
  });

  it("says why a file can't be used", async () => {
    state.writes["POST /api/imports"] = () => [
      201,
      ["price_type", "no_match"].map((reason) => ({
        file_name: `${reason}.csv`,
        kind: "prices",
        staged: null,
        prices: null,
        error: { code: "tase_invalid", message: "x", details: { reason, line: 4 } },
      })),
    ];
    renderPage();
    await add(s.add.pick);
    expect(await screen.findByText(/Line 4: the price isn't a closing price/)).toBeInTheDocument();
    expect(screen.getByText(/Its prices agree with none of your bonds/)).toBeInTheDocument();
  });
});

function trackFile(over: Partial<TrackFile> = {}): TrackFile {
  return {
    key: "c".repeat(64),
    dataset: "pensia",
    file_type: "csv",
    first_month: "2023-11-01",
    last_month: "2023-12-01",
    months: 2,
    tracks: 2,
    new_tracks: 2,
    rows: 4,
    new: 4,
    equal: 0,
    differing: 0,
    updated_tracks: 0,
    first_differing_track: null,
    first_differing_month: null,
    first_differing_name: null,
    ...over,
  };
}

function tracksUpload(tracks: TrackFile): [number, unknown] {
  return [201, [{ file_name: "tracks.csv", kind: "tracks", staged: null, error: null, tracks }]];
}

const TRACKS_TITLE = "Pension tracks: monthly returns, fees and assets (Pensia-net)";

const NOT_ADMIN = {
  id: 2,
  email: "a@b.c",
  name: "n",
  locale: "en",
  is_local: false,
  is_admin: false,
};

describe("shared files and the administrator", () => {
  it("tells a manager who isn't an admin that only the admin adds a track file or a price file", async () => {
    state.writes["GET /api/me"] = () => [200, NOT_ADMIN];
    state.writes["POST /api/imports"] = () => tracksUpload(trackFile());
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "tracks.csv")] } });
    const preview = await screen.findByRole("article", { name: TRACKS_TITLE });
    expect(within(preview).getByText(s.sharedAdminOnly)).toBeInTheDocument();
    expect(within(preview).queryByRole("button", { name: /Save/ })).toBeNull();
    expect(within(preview).getByRole("button", { name: s.tracks.discard })).toBeInTheDocument();
  });

  it("says the same for a Maya price file", async () => {
    state.writes["GET /api/me"] = () => [200, NOT_ADMIN];
    state.priceGaps = [gap()];
    state.writes["POST /api/imports"] = () => pricesUpload(priceFile());
    renderPage();
    fireEvent.change(await screen.findByLabelText("Add the price history of Money fund"), {
      target: { files: [new File(["x"], "prices.csv")] },
    });
    const prices = await screen.findByRole("article", { name: "Prices of Money fund" });
    expect(within(prices).getByText(s.sharedAdminOnly)).toBeInTheDocument();
    expect(within(prices).queryByRole("button", { name: /Save/ })).toBeNull();
  });
});

describe("pension and gemel track files", () => {
  it("previews a file and saves it", async () => {
    state.writes["POST /api/imports"] = () => tracksUpload(trackFile());
    state.writes[`POST /api/imports/tracks/${"c".repeat(64)}/commit`] = () => [
      200,
      trackFile({ new: 3, differing: 1, equal: 0 }),
    ];
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "tracks.csv")] } });
    const preview = await screen.findByRole("article", { name: TRACKS_TITLE });
    expect(preview).toHaveTextContent("2 months: 11/2023–12/2023.");
    expect(preview).toHaveTextContent("2 tracks (2 new).");
    expect(preview).toHaveTextContent(
      "4 entries (a track in a month): 4 new, 0 already saved, 0 different from what is saved.",
    );
    expect(preview).not.toHaveTextContent(s.tracks.notUsed); // a pension's tracks are used
    expect(within(preview).queryByRole("alert")).toBeNull();
    fireEvent.click(
      within(preview).getByRole("button", { name: "Save 4 new or replaced entries" }),
    );
    const done = await screen.findByText(/Saved: Pension tracks/);
    expect(done).toHaveTextContent(
      "3 new entries added, 1 replaced, 0 tracks renamed or described again.",
    );
    expect(done).not.toHaveTextContent(s.tracks.notUsed);
    fireEvent.click(within(done).getByRole("button", { name: s.tracks.close }));
    await waitFor(() => {
      expect(screen.queryByText(/Saved: Pension tracks/)).toBeNull();
    });
  });

  it("names the first entry that differs, and what the save does with it", async () => {
    const differing = trackFile({
      dataset: "gemel",
      new: 0,
      equal: 3,
      differing: 1,
      first_differing_track: 2001,
      first_differing_month: "2023-12-01",
      first_differing_name: "Gemel track",
    });
    state.writes["POST /api/imports"] = () => tracksUpload(differing);
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "tracks.csv")] } });
    const preview = await screen.findByRole("article", {
      name: "Gemel tracks: monthly returns, fees and assets (Gemel-net)",
    });
    expect(within(preview).getByRole("alert")).toHaveTextContent(
      "One entry differs from what is saved: Gemel track (2001), 12/2023. The regulator restates its figures, so saving replaces it with this file's.",
    );
    expect(
      within(preview).getByRole("button", { name: "Save one new or replaced entry" }),
    ).toBeInTheDocument();
    expect(preview).toHaveTextContent(s.tracks.notUsed); // gemel tracks: stored only
    fireEvent.click(within(preview).getByRole("button", { name: s.tracks.discard }));
    await waitFor(() => {
      expect(screen.queryByRole("article", { name: /Gemel tracks/ })).toBeNull();
    });
    expect(writes("POST")).toHaveLength(1); // nothing was committed
  });

  it("words the differing entries without a name, the asset mix and a file with nothing new", async () => {
    state.writes["POST /api/imports"] = () =>
      tracksUpload(
        trackFile({
          file_type: "mix",
          new: 0,
          equal: 1,
          differing: 2,
          first_differing_track: 1001,
          first_differing_month: "2023-12-01",
        }),
      );
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "mix.xml")] } });
    const mix = await screen.findByRole("article", {
      name: "Pension tracks: asset mix (Pensia-net)",
    });
    expect(within(mix).getByRole("alert")).toHaveTextContent(
      "2 entries differ from what is saved. The first: track 1001, 12/2023.",
    );
    fireEvent.click(within(mix).getByRole("button", { name: s.tracks.discard }));
    state.writes["POST /api/imports"] = () => tracksUpload(trackFile({ new: 0, equal: 4 }));
    fireEvent.change(input, { target: { files: [new File(["y"], "tracks.csv")] } });
    expect(await screen.findByText(s.tracks.nothingNew)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Save/ })).toBeNull();
  });

  it.each([
    [{ new: 0, equal: 4, updated_tracks: 1 }, "Save one renamed track"],
    [{ new: 0, equal: 4, updated_tracks: 2 }, "Save 2 renamed tracks"],
    [
      { new: 3, differing: 1, updated_tracks: 2 },
      "Save 2 renamed tracks and 4 new or replaced entries",
    ],
    [
      { new: 1, equal: 3, updated_tracks: 1 },
      "Save one renamed track and one new or replaced entry",
    ],
    [{ new: 4, updated_tracks: 0 }, "Save 4 new or replaced entries"],
  ])("words the save button for %j", async (over, label) => {
    state.writes["POST /api/imports"] = () => tracksUpload(trackFile(over));
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "tracks.csv")] } });
    const preview = await screen.findByRole("article", { name: TRACKS_TITLE });
    expect(within(preview).getByRole("button", { name: label })).toBeInTheDocument();
  });

  it.each([
    [
      { updated_tracks: 1 },
      "One saved track has new pension fund details in this file.",
      "Save the pension fund of one track",
    ],
    [
      { updated_tracks: 2 },
      "2 saved tracks have new pension fund details in this file.",
      "Save the pension fund of 2 tracks",
    ],
    [
      { updated_tracks: 2, new: 1, equal: 3 },
      "2 saved tracks have new pension fund details in this file.",
      "Save the pension fund of 2 tracks and one new or replaced entry",
    ],
  ])("offers to save an asset mix that changes a fund: %j", async (over, note, label) => {
    const file = trackFile({ file_type: "mix", new: 0, equal: 4, ...over });
    state.writes["POST /api/imports"] = () => tracksUpload(file);
    state.writes[`POST /api/imports/tracks/${file.key}/commit`] = () => [200, file];
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "mix.xml")] } });
    const preview = await screen.findByRole("article", {
      name: "Pension tracks: asset mix (Pensia-net)",
    });
    expect(preview).toHaveTextContent(note);
    expect(preview).not.toHaveTextContent(s.tracks.nothingNew);
    fireEvent.click(within(preview).getByRole("button", { name: label }));
    expect(await screen.findByText(/Saved: Pension tracks/)).toHaveTextContent(
      `Tracks whose pension fund was updated: ${String(over.updated_tracks)}.`,
    );
  });

  it("says why a file can't be used, and when saving it fails", async () => {
    const failure = (file: string, details: Record<string, unknown>) => ({
      file_name: file,
      kind: "tracks",
      staged: null,
      tracks: null,
      error: { code: "track_invalid", message: "x", details },
    });
    state.writes["POST /api/imports"] = () => [
      201,
      [
        failure("a.csv", { reason: "columns", line: 7, count: 3, expected: 33 }),
        failure("b.csv", { reason: "id_clash", track: 1001, stored: "pensia", file: "gemel" }),
        failure("c.csv", { reason: "from the future" }),
        {
          file_name: "big.csv",
          kind: "report",
          staged: null,
          error: { code: "track_file_too_large", message: "x", details: {} },
        },
      ],
    ];
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "tracks.csv")] } });
    expect(await screen.findAllByText(s.upload.track_invalid, { exact: false })).toHaveLength(3);
    expect(
      screen.getByText("(Line 7 has 3 columns instead of 33.)", { exact: false }),
    ).toBeVisible();
    expect(
      screen.getByText(
        "(Track 1001 is already saved from Pensia-net data, and this file is Gemel-net data.)",
        {
          exact: false,
        },
      ),
    ).toBeVisible();
    expect(screen.getByText(s.tracks.invalid.other, { exact: false })).toBeVisible();
    expect(screen.getByText(s.upload.track_file_too_large, { exact: false })).toBeVisible();

    state.writes["POST /api/imports"] = () => tracksUpload(trackFile());
    state.writes[`POST /api/imports/tracks/${"c".repeat(64)}/commit`] = () => [
      409,
      {
        code: "track_file_refused",
        message: "x",
        details: { reason: "id_clash", track: 1001, stored: "pensia", file: "gemel" },
      },
    ];
    fireEvent.change(input, { target: { files: [new File(["x"], "again.csv")] } });
    const preview = await screen.findByRole("article", { name: TRACKS_TITLE });
    fireEvent.click(
      within(preview).getByRole("button", { name: "Save 4 new or replaced entries" }),
    );
    expect(
      await screen.findByText(s.errors.track_file_refused, { exact: false }),
    ).toHaveTextContent(
      "(Track 1001 is already saved from Pensia-net data, and this file is Gemel-net data.)",
    );
  });

  it("counts a changed name on its own, and words months and rows plainly", async () => {
    state.writes["POST /api/imports"] = () =>
      tracksUpload(trackFile({ new: 0, equal: 4, updated_tracks: 2 }));
    renderPage();
    const input = await screen.findByLabelText(s.add.pick);
    fireEvent.change(input, { target: { files: [new File(["x"], "tracks.csv")] } });
    const preview = await screen.findByRole("article", { name: TRACKS_TITLE });
    expect(preview).toHaveTextContent("2 saved tracks have a new name or description");
    expect(
      within(preview).getByRole("button", { name: "Save 2 renamed tracks" }),
    ).toBeInTheDocument();
    state.writes["POST /api/imports"] = () => [
      201,
      [
        {
          file_name: "m.xml",
          kind: "tracks",
          staged: null,
          tracks: null,
          error: {
            code: "track_invalid",
            message: "x",
            details: { reason: "mix_sum", track: 7, month: "2023-12-01", total: "99" },
          },
        },
      ],
    ];
    fireEvent.change(input, { target: { files: [new File(["y"], "m.xml")] } });
    expect(
      await screen.findByText(
        "(Track 7, 12/2023: the main asset classes add up to 99%, not 100%.)",
        {
          exact: false,
        },
      ),
    ).toBeVisible();
  });
});

// What members' assistants suggest (#307).
describe("suggested answers", () => {
  const p = s.proposals;
  const QUIET: Quiet = {
    account_id: 1,
    start: "2026-01-01",
    end: "2026-01-31",
    last_trade: null,
  } as Quiet;
  const GONE: Unmatched = {
    out_id: 8,
    sender_id: 1,
    security_id: 41,
    quantity: "5",
    value_date: "2026-02-03",
  } as Unmatched;

  function proposal(id: number, over: Partial<Proposal>): Proposal {
    return {
      id,
      seen: `seen-${String(id)}`,
      mine: true,
      sender: "Dana",
      reason: "The letter says so",
      source: "Email of 03/02/2026",
      created_at: "2026-12-01T10:00:00Z",
      answer: { answer: "none", types: [], tags: [] },
      arrivals: [],
      ...over,
    };
  }
  const given = () =>
    proposal(2, { unmatched: GONE, answer: { answer: "given", types: [], tags: [] } });

  beforeEach(() => {
    state.accounts = [account(1, { display_name: "Broker" })];
    state.securities = [security(41, "Alpha")];
    state.quiet = [QUIET];
    state.unmatched = [GONE];
    state.proposals = [proposal(1, { quiet: QUIET }), given()];
  });

  const card = async (kind: string) => screen.findByRole("article", { name: kind });
  const panel = async () => screen.findByRole("region", { name: p.title });

  it("shows one on its question's card, and approving it there records the answer", async () => {
    state.writes["POST /api/proposals/approve"] = () => {
      state.proposals = state.proposals.filter((x) => x.id !== 2);
      state.unmatched = [];
      return [200, { approved: [2], not_approved: [] }];
    };
    renderPage();
    const found = within(await card(s.transfer.kind));
    expect(await found.findByText(/Your assistant suggests:/)).toHaveTextContent(s.outcome.given);
    expect(found.getByText("The letter says so")).toBeInTheDocument();
    expect(found.getByText("Email of 03/02/2026")).toBeInTheDocument();
    expect(found.getByText(new RegExp(p.effects.given))).toBeInTheDocument();
    fireEvent.click(found.getByRole("button", { name: p.approve }));
    await waitFor(() => {
      expect(writes("POST")[0]?.body).toEqual({
        proposals: [{ id: 2, seen: "seen-2", another: false }],
      });
    });
    // As after the person's own answer: what was recorded, and the way to change it.
    expect(
      await found.findByText(s.outcome.done.given.replace("{{date}}", "03/02/2026")),
    ).toBeInTheDocument();
    expect(found.getByRole("button", { name: s.questions.changeAnswer })).toBeInTheDocument();
    expect(found.queryByText(/Your assistant suggests:/)).toBeNull();
  });

  it("approves those ticked, none beforehand, and says which weren't and why", async () => {
    state.proposals.push(
      proposal(3, {
        mine: false,
        tags: { security_id: 41, security_name: "Alpha" },
        answer: { answer: "tags", types: [], tags: ["Goal"] },
      }),
    );
    state.writes["POST /api/proposals/approve"] = () => {
      state.proposals = state.proposals.filter((x) => x.id === 2);
      return [200, { approved: [3], not_approved: [{ id: 1, code: "proposal_changed" }] }];
    };
    renderPage();
    const found = within(await panel());
    const boxes = found.getAllByRole("checkbox");
    expect(boxes).toHaveLength(3);
    for (const box of boxes) expect(box).not.toBeChecked();
    expect(found.getByRole("button", { name: p.approveChosen })).toBeDisabled();
    expect(found.getByRole("checkbox", { name: /Tags for .*Alpha.*suggests: .*Goal/ })).toBe(
      boxes[2],
    );
    expect(found.getByText(/Dana.*'s assistant suggests:/)).toHaveTextContent("Goal");
    fireEvent.click(boxes[0] as HTMLElement);
    fireEvent.click(boxes[1] as HTMLElement);
    fireEvent.click(boxes[1] as HTMLElement);
    fireEvent.click(boxes[2] as HTMLElement);
    fireEvent.click(found.getByRole("button", { name: p.approveChosen }));
    await waitFor(() => {
      expect(writes("POST")[0]?.body).toEqual({
        proposals: [
          { id: 1, seen: "seen-1", another: false },
          { id: 3, seen: "seen-3", another: false },
        ],
      });
    });
    const said = await screen.findByRole("alert");
    expect(said).toHaveTextContent(p.refused);
    expect(said).toHaveTextContent("Were there any transactions at Broker");
    expect(said).toHaveTextContent(s.errors.proposal_changed);
  });

  it("one whose question changed since it was ticked isn't ticked any more", async () => {
    const client = renderPage();
    const found = within(await panel());
    fireEvent.click(found.getAllByRole("checkbox")[0] as HTMLElement);
    expect(found.getAllByRole("checkbox")[0]).toBeChecked();
    state.proposals = [proposal(1, { quiet: QUIET, seen: "seen-1b" }), given()];
    await act(async () => {
      await client.invalidateQueries();
    });
    await waitFor(() => {
      expect(found.getAllByRole("checkbox")[0]).not.toBeChecked();
    });
  });

  it("one alone is on its card only", async () => {
    state.proposals = [given()];
    renderPage();
    const found = within(await card(s.transfer.kind));
    expect(await found.findByText(/Your assistant suggests:/)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: p.title })).toBeNull();
  });

  it("isn't on a card that asks something else than the assistant was asked", async () => {
    state.proposals = [
      proposal(2, {
        unmatched: { ...GONE, quantity: "6" },
        answer: { answer: "sold", types: [], tags: [] },
      }),
    ];
    renderPage();
    expect(within(await panel()).getAllByRole("checkbox")).toHaveLength(1);
    expect(within(await card(s.transfer.kind)).queryByText(/suggests:/)).toBeNull();
  });

  it("declines one, and the question stays", async () => {
    state.writes["POST /api/proposals/2/decline"] = () => {
      state.proposals = state.proposals.filter((x) => x.id !== 2);
      return [204, null];
    };
    renderPage();
    const found = within(await card(s.transfer.kind));
    fireEvent.click(await found.findByRole("button", { name: /^Decline the suggestion/ }));
    await waitFor(() => {
      expect(found.queryByText(/suggests:/)).toBeNull();
    });
    expect(found.getByRole("button", { name: s.outcome.sold })).toBeInTheDocument();
  });

  it("says why when nothing could be decided", async () => {
    state.writes["POST /api/proposals/2/decline"] = () => [
      409,
      { code: "rebuild_running", message: "", details: {} },
    ];
    renderPage();
    const found = within(await card(s.transfer.kind));
    fireEvent.click(await found.findByRole("button", { name: /^Decline the suggestion/ }));
    expect(await screen.findByRole("alert")).toHaveTextContent(s.errors.rebuild_running);
  });

  it("a viewer sees it on the card and decides nothing", async () => {
    state.portfolios = [{ id: 1, name: "Mine", locale: "en", role: "view" }];
    state.proposals = [{ ...given(), mine: false, sender: null }];
    renderPage();
    const found = within(await card(s.transfer.kind));
    expect(await found.findByText(/An assistant suggests:/)).toBeInTheDocument();
    expect(found.queryByRole("button", { name: p.approve })).toBeNull();
    expect(screen.queryByRole("region", { name: p.title })).toBeNull();
  });

  it("words every kind of answer as its card's buttons do", async () => {
    const answer = (value: string, over: Partial<Proposal["answer"]> = {}) => ({
      answer: value,
      types: [],
      tags: [],
      ...over,
    });
    const split = {
      account_id: 1,
      security_id: 41,
      security_name: "Alpha",
      start: "2025-01-31",
      end: "2025-02-28",
      units_before: "10",
      units_after: "100",
    };
    const pair = {
      out_id: 20,
      in_id: 21,
      security_id: 41,
      quantity: "4",
      business_days: 1,
    };
    const cash = {
      out_id: 30,
      in_id: 31,
      currency: "ILS",
      out_amount: "100",
      in_amount: "100",
      sender_id: 1,
      account_id: 2,
      out_date: "2026-01-01",
      in_date: "2026-01-02",
    } as CashPair;
    const arrival = {
      out_id: 40,
      sender_id: 1,
      security_id: 41,
      account_id: 2,
      accounts: [2],
      quantity: "5",
      value_date: "2026-01-01",
    } as Arrival;
    const track = {
      account_id: 2,
      open: true,
      candidates: [{ track_id: 5, name: "General", last_month: null }],
    } as unknown as TrackLink;
    const closed = { account_id: 2, data_as_of: "2026-01-31", open: true, answer: null } as const;
    const note = { code: "note", params: {}, text: "A note" };
    const fund = {
      survivor_id: 41,
      duplicate_id: 42,
      note,
      shared: false,
    } as NonNullable<Proposal["same_fund"]>;
    const kind = {
      security_id: 41,
      shared: false,
      answer: null,
      note,
    } as NonNullable<Proposal["security_kind"]>;
    state.accounts.push(account(2, { display_name: "Other" }));
    const cases: [Partial<Proposal>, string][] = [
      [{ split, answer: answer("split") }, s.splits.yes],
      [{ split, answer: answer("trade") }, s.splits.bought],
      [{ split: { ...split, units_after: "1" }, answer: answer("trade") }, s.splits.sold],
      [{ pair, answer: answer("pair") }, s.pair.yes],
      [{ cash_pair: cash, answer: answer("pair") }, s.cash.yes],
      [{ cash_pair: cash, answer: answer("not_a_transfer") }, s.cash.no],
      [{ arrivals: [arrival], answer: answer("arrival", { account_id: 2 }) }, "they arrived at"],
      [{ arrivals: [arrival], answer: answer("elsewhere") }, s.outcome.elsewhere],
      [{ track, answer: answer("track", { track_id: 5 }) }, "General"],
      [{ track, answer: answer("none_of_these") }, s.track.none],
      [{ closed, answer: answer("closed") }, s.closed.yes],
      [{ closed, answer: answer("kept_open") }, s.closed.no],
      [{ same_fund: fund, answer: answer("same") }, s.sameFund.yes],
      [{ same_fund: fund, answer: answer("different") }, s.sameFund.no],
      [{ security_kind: kind, answer: answer("bond") }, en.security.kinds.bond],
    ];
    state.quiet = [];
    state.unmatched = [];
    state.proposals = cases.map(([over], i) => proposal(100 + i, over));
    state.writes["POST /api/proposals/approve"] = () => [
      200,
      { approved: state.proposals.map((x) => x.id), not_approved: [] },
    ];
    renderPage();
    const found = within(await panel());
    const said = found.getAllByText(/Your assistant suggests:/).map((e) => e.textContent);
    expect(said).toHaveLength(cases.length);
    cases.forEach(([, words], i) => {
      expect(said[i]).toContain(words);
    });
    for (const box of found.getAllByRole("checkbox")) fireEvent.click(box);
    fireEvent.click(found.getByRole("button", { name: p.approveChosen }));
    // Each leaves its card with what was recorded.
    expect(await screen.findAllByRole("article")).not.toHaveLength(0);
  });

  // What a waiting file asks (#424): on its own card.
  type FileAsked = NonNullable<Proposal["file"]>;
  const ofFile = (
    id: number,
    asks: FileAsked["asks"],
    over: Partial<Proposal["answer"]>,
    file: Partial<FileAsked> = {},
  ) =>
    proposal(id, {
      file: {
        import_id: 1,
        file_name: "report.xlsx",
        institution: "spark",
        report_kind: "transactions",
        asks,
        of_property: false,
        number: null,
        pair: null,
        ...file,
      },
      answer: { answer: asks, types: [], tags: [], ...over },
    });
  const waitingFile = (over: Partial<Import> = {}) =>
    staged(
      { institution: "spark", account_id: null, period_source: "suggested", ...over },
      {
        ready: false,
        blockers: ["assign an account"],
        account_question: {
          decision: "create",
          suggested_account_id: null,
          candidates: [],
          needs_kind: true,
          may_create: true,
          default_name: "Spark",
          number: null,
        },
        estimated_rows: [
          {
            file_row_index: 1,
            raw_action: "Moved",
            amount: "1200",
            within_from: "2026-01-01",
            within_to: "2026-03-31",
            estimated_date: "2026-02-15",
            basis: "mid-period",
          },
        ],
      },
    );
  const NEW = ofFile(6, "account", { answer: "new", name: "Savings", account_kind: "gemel" });
  const PERIOD = ofFile(7, "period", { start: "2026-01-01", end: "2026-04-30" });

  it("shows what a file asks beside each step of its card, and approves one there", async () => {
    state.imports = [waitingFile()];
    state.quiet = [];
    state.unmatched = [];
    const day = { raw_action: "Moved", amount: "1200", day: "2026-02-03" };
    state.proposals = [NEW, PERIOD, ofFile(8, "row_dates", { answer: "dates", row_days: [day] })];
    state.writes["POST /api/proposals/approve"] = () => {
      state.proposals = state.proposals.filter((x) => x.id !== 6);
      state.imports = [waitingFile({ account_id: 1 })];
      return [200, { approved: [6], not_approved: [] }];
    };
    renderPage();
    const found = within(await screen.findByRole("article", { name: "report.xlsx" }));
    const said = (await found.findAllByText(/Your assistant suggests:/)).map((e) => e.textContent);
    expect(said).toHaveLength(3);
    expect(said[0]).toMatch(/a new account, .*Savings.* \(.+\)/);
    expect(said[1]).toMatch(/from .*01\/01\/2026.* to .*30\/04\/2026/);
    expect(said[2]).toMatch(/Moved.*1,200\.00.*03\/02\/2026/);
    expect(found.getByText(new RegExp(p.effects.file_period))).toBeInTheDocument();
    // The card's own form stays, for another answer.
    expect(found.getByRole("button", { name: s.import.createAccount })).toBeInTheDocument();
    fireEvent.click(found.getAllByRole("button", { name: p.approve })[0] as HTMLElement);
    await waitFor(() => {
      expect(writes("POST")[0]?.body).toEqual({
        proposals: [{ id: 6, seen: "seen-6", another: false }],
      });
    });
    await waitFor(() => {
      expect(found.getAllByText(/Your assistant suggests:/)).toHaveLength(2);
    });
    // All of them are in the list too, each with its question.
    const list = within(await panel());
    expect(list.getAllByRole("checkbox")).toHaveLength(2);
    expect(list.getByText(/Which period does the file .*report\.xlsx.* cover\?/)).toBeVisible();
  });

  it("says on the file's card why one wasn't approved, and declines one", async () => {
    state.imports = [
      waitingFile({ report_kind: "holdings", as_of: "2026-03-31", as_of_source: "file" }),
    ];
    state.proposals = [ofFile(9, "date", { day: "2026-03-30" })];
    state.writes["POST /api/proposals/approve"] = () => [
      200,
      { approved: [], not_approved: [{ id: 9, code: "future_date" }] },
    ];
    state.writes["POST /api/proposals/9/decline"] = () => {
      state.proposals = [];
      return [204, null];
    };
    renderPage();
    const found = within(await screen.findByRole("article", { name: "report.xlsx" }));
    expect(await found.findByText(/Your assistant suggests:/)).toHaveTextContent("30/03/2026");
    expect(screen.queryByRole("region", { name: p.title })).toBeNull(); // one alone
    fireEvent.click(found.getByRole("button", { name: p.approve }));
    expect(await found.findByRole("alert")).toHaveTextContent(s.errors.future_date);
    fireEvent.click(found.getByRole("button", { name: /^Decline the suggestion/ }));
    await waitFor(() => {
      expect(found.queryByText(/Your assistant suggests:/)).toBeNull();
    });
  });

  it("says that the account gets the file's number, and calls a mortgage's a property", async () => {
    const account = { answer: "account", account_id: 1 };
    state.proposals = [
      ofFile(6, "account", account, { number: "12-345" }),
      ofFile(7, "account", account, { of_property: true }),
    ];
    renderPage();
    const list = within(await panel());
    expect(list.getByText(/gets the number .*12-345/)).toBeInTheDocument();
    expect(list.getByText(/Which property is the file .*report\.xlsx.* for\?/)).toBeVisible();
    expect(list.getByText(new RegExp(p.effects.file_property))).toBeInTheDocument();
  });

  it("lists whether a file's row is one that was added, with both movements", async () => {
    const repair = {
      type: "FEE_OTHER",
      property_item: "repair",
      security: null,
      quantity: null,
    } as const;
    const pair = (number: number) => ({
      number,
      row: alike("own", { ...repair, day: "2026-03-20", amount: "-500" }),
      other: alike("k", { ...repair, day: "2026-03-10", amount: "-500", source: "A bill" }),
    });
    state.proposals = [
      ofFile(6, "row_same", { answer: "same" }, { pair: pair(7) }),
      ofFile(7, "row_same", { answer: "different" }, { pair: pair(8) }),
    ];
    renderPage();
    const found = await panel();
    const [same, different] = within(found).getAllByRole("listitem");
    expect(same).toHaveTextContent(/Is row 7 of the file .*report\.xlsx.* a movement/);
    expect(same).toHaveTextContent(/In the file: 20\/03\/2026 · Repair/);
    expect(same).toHaveTextContent(/Saved in tik, from .*A bill.*: 10\/03\/2026 · Repair/);
    expect(same).toHaveTextContent(en.data.added.yesSame);
    expect(same).toHaveTextContent(p.effects.file_row_same);
    expect(different).toHaveTextContent(en.data.added.noDifferent);
    expect(different).toHaveTextContent(p.effects.file_row_different);
  });

  it.each([
    [{ answer: "account", account_id: 1 }, "Broker"],
    [{ answer: "new", name: "Plain" }, "a new account"],
  ])("lists one alone where its file's card is a closed line: %o", async (answer, words) => {
    state.imports = [1, 2, 3, 4].map((id) => waitingFile({ id, file_name: `${String(id)}.xlsx` }));
    state.proposals = [ofFile(6, "account", answer)];
    renderPage();
    expect(within(await panel()).getByText(/Your assistant suggests:/)).toHaveTextContent(words);
  });

  const HOME: NonNullable<Proposal["new_property"]> = {
    name: "Beach flat",
    country: "IL",
    currency: "ILS",
    occupancy: "rented",
    first_value: { date: "2025-01-05", month_only: false, amount: "900000.50", kind: "purchase" },
    city: "Haifa",
    street: "Example 12",
    area_sqm: "82.5",
    has_mortgage: null,
    house_price_index: null,
    nadlan_url: null,
    land_parcel: null,
    alike: [],
  };
  const home = (id: number, over: Partial<typeof HOME> = {}) =>
    proposal(id, {
      new_property: { ...HOME, ...over },
      answer: { answer: "new_property", types: [], tags: [] },
    });

  it("shows a new property as its form has it, and adds it once ticked", async () => {
    state.proposals = [home(5)];
    state.writes["POST /api/proposals/approve"] = () => {
      state.proposals = [];
      return [200, { approved: [5], not_approved: [] }];
    };
    renderPage();
    const found = within(await panel());
    const text = (await panel()).textContent;
    for (const words of ["Example 12", "Haifa", "Israel", "82.5", "Rented out", "Not said"])
      expect(text).toContain(words);
    expect(text).toMatch(/Purchase price.*900,000\.50.*05\/01\/2025/);
    expect(text).toContain(p.effects.new_property);
    fireEvent.click(found.getByRole("checkbox", { name: /A new property: .*Beach flat/ }));
    fireEvent.click(found.getByRole("button", { name: p.approveChosen }));
    await waitFor(() => {
      expect(writes("POST")[0]?.body).toEqual({
        proposals: [{ id: 5, seen: "seen-5", another: false }],
      });
    });
    await waitFor(() => {
      expect(screen.queryByRole("region", { name: p.title })).toBeNull();
    });
  });

  it("asks whether one like a property that is there is another one, before it is added", async () => {
    const like = (account_id: number, name: string, same_name: boolean, same_address: boolean) => ({
      account_id,
      name,
      same_name,
      same_address,
    });
    state.proposals = [
      home(5, {
        country: "US",
        currency: "USD",
        city: null,
        street: null,
        area_sqm: null,
        has_mortgage: true,
        first_value: { ...HOME.first_value, month_only: true, kind: "known_value" },
        alike: [
          like(7, "Beach flat", true, false),
          like(8, "Old one", false, true),
          like(9, "Both", true, true),
        ],
      }),
    ];
    state.writes["POST /api/proposals/approve"] = () => [
      200,
      { approved: [], not_approved: [{ id: 5, code: "bad_area" }] },
    ];
    renderPage();
    const found = within(await panel());
    expect(found.getByText(/already have a property called .*Beach flat/)).toBeInTheDocument();
    expect(found.getByText(/Old one.* seems to be at the same address/)).toBeInTheDocument();
    expect(found.getByText(/Both.*, with the same name and/)).toBeInTheDocument();
    expect((await panel()).textContent).toMatch(/Known value.*01\/2025/);
    expect((await panel()).textContent).toContain(p.effects.new_property_no_index);
    const add = found.getByRole("checkbox", { name: /A new property/ });
    const another = found.getByRole("checkbox", { name: p.home.another });
    expect(add).toBeDisabled();
    fireEvent.click(another);
    fireEvent.click(add);
    expect(add).toBeChecked();
    fireEvent.click(another); // taken back: it isn't approved any more
    expect(add).not.toBeChecked();
    expect(found.getByRole("button", { name: p.approveChosen })).toBeDisabled();
    fireEvent.click(another);
    fireEvent.click(found.getByRole("button", { name: p.approveChosen }));
    await waitFor(() => {
      expect(writes("POST")[0]?.body).toEqual({
        proposals: [{ id: 5, seen: "seen-5", another: true }],
      });
    });
    // Refused as the property's own form refuses it.
    const said = await screen.findByRole("alert");
    expect(said).toHaveTextContent("Beach flat");
    expect(said).toHaveTextContent(en.realEstate.form.errors.bad_area);
  });

  const ACCOUNT: NonNullable<Proposal["new_account"]> = {
    institution: "spark",
    name: "Study fund",
    kind: "hishtalmut",
    number: null,
    alike: [],
  };
  const newAccount = (id: number, over: Partial<typeof ACCOUNT> = {}) =>
    proposal(id, {
      new_account: { ...ACCOUNT, ...over },
      answer: { answer: "new_account", types: [], tags: [] },
    });
  const likeAccount = (
    account_id: number,
    name: string,
    over: Partial<(typeof ACCOUNT)["alike"][number]>,
  ) => ({
    account_id,
    name,
    number: null,
    same_name: false,
    like_number: false,
    taken: false,
    ...over,
  });

  it("shows a new account, and adds it once ticked", async () => {
    state.proposals = [newAccount(5)];
    state.writes["POST /api/proposals/approve"] = () => {
      state.proposals = [];
      return [200, { approved: [5], not_approved: [] }];
    };
    renderPage();
    const found = within(await panel());
    const text = (await panel()).textContent;
    for (const words of ["Spark", "Account number: not given", p.effects.new_account])
      expect(text).toContain(words);
    expect(text).toContain(`Kind: ${en.data.kinds.hishtalmut}`);
    fireEvent.click(found.getByRole("checkbox", { name: /A new account: .*Study fund/ }));
    fireEvent.click(found.getByRole("button", { name: p.approveChosen }));
    await waitFor(() => {
      expect(writes("POST")[0]?.body).toEqual({
        proposals: [{ id: 5, seen: "seen-5", another: false }],
      });
    });
  });

  it("asks whether an account like one that is there is another one", async () => {
    state.proposals = [
      newAccount(5, {
        number: "654321",
        alike: [
          likeAccount(7, "Study fund", { same_name: true }),
          likeAccount(8, "Old one", { like_number: true, number: "12-654321" }),
          likeAccount(9, "study fund", { same_name: true, like_number: true, number: "65-4321" }),
        ],
      }),
    ];
    state.writes["POST /api/proposals/approve"] = () => [
      200,
      { approved: [], not_approved: [{ id: 5, code: "same_account" }] },
    ];
    renderPage();
    const found = within(await panel());
    expect(found.getByText(/already have an account called .*Study fund/)).toBeInTheDocument();
    expect(found.getByText(/Old one.* has a similar number: .*12-654321/)).toBeInTheDocument();
    expect(found.getByText(/same name and a similar number: .*65-4321/)).toBeInTheDocument();
    const add = found.getByRole("checkbox", { name: /A new account/ });
    expect(add).toBeDisabled();
    fireEvent.click(found.getByRole("checkbox", { name: p.account.another }));
    fireEvent.click(add);
    fireEvent.click(found.getByRole("button", { name: p.approveChosen }));
    await waitFor(() => {
      expect(writes("POST")[0]?.body).toEqual({
        proposals: [{ id: 5, seen: "seen-5", another: true }],
      });
    });
    expect(await screen.findByRole("alert")).toHaveTextContent(en.data.errors.same_account);
  });

  it("can't add an account whose number another one has", async () => {
    state.proposals = [
      newAccount(5, {
        number: "12-3",
        alike: [likeAccount(7, "Bank", { like_number: true, taken: true, number: "12-3" })],
      }),
    ];
    renderPage();
    const found = within(await panel());
    expect(found.getByText(/Bank.* has this same number/)).toBeInTheDocument();
    expect(found.getByRole("checkbox", { name: /A new account/ })).toBeDisabled();
    expect(found.queryByRole("checkbox", { name: p.account.another })).toBeNull();
    expect(found.getByRole("button", { name: /^Decline/ })).toBeEnabled();
  });

  it("shows a property's details beside those it has now", async () => {
    const changes: NonNullable<Proposal["details"]>["changes"] = [
      { field: "name", now: "Home", proposed: "Our flat" },
      { field: "occupancy", now: "rented", proposed: "lived_in" },
      { field: "city", now: "Haifa", proposed: "Jerusalem" },
      { field: "area_sqm", now: "80", proposed: "82.5" },
      { field: "has_mortgage", now: null, proposed: "false" },
    ];
    const details = {
      account_id: 7,
      name: "Home",
      country: "IL",
      changes,
      house_price_index: null,
    };
    const answer = { answer: "details", types: [], tags: [] };
    state.proposals = [
      proposal(5, { details, answer }),
      proposal(6, {
        details: {
          ...details,
          changes: [
            { field: "has_mortgage", now: "false", proposed: "true" },
            { field: "occupancy", now: "lived_in", proposed: "rented" },
          ],
        },
        answer,
      }),
    ];
    renderPage();
    const found = within(await panel());
    expect(found.getAllByRole("checkbox", { name: /Details of .*Home/ })).toHaveLength(2);
    const text = (await panel()).textContent.replace(/[\u2066-\u2069]/g, "");
    for (const words of [
      "Our flat (now: Home)",
      "Lived in (now: Rented out)",
      "Jerusalem (now: Haifa)",
      "82.5 m² (now: 80 m²)",
      "No (now: not known)",
      "Yes (now: No)",
      `${p.effects.details_city} ${p.effects.details_lived_in}`,
      `${p.effects.details} ${p.effects.details_rented}`,
    ])
      expect(text).toContain(words);
  });

  it("shows a saved value beside its correction, and says when it changed meanwhile", async () => {
    type Correction = NonNullable<Proposal["value_correction"]>;
    const now: Correction["now"] = {
      date: "2025-06-01",
      month_only: false,
      amount: "950000",
      kind: "appraisal",
    };
    const bought: Correction["now"] = { ...now, date: "2025-01-05", kind: "purchase" };
    const correction = (id: number, was: typeof now, over: Partial<typeof now>) =>
      proposal(id, {
        value_correction: {
          account_id: 7,
          name: "Home",
          currency: "ILS",
          now: was,
          proposed: { ...was, ...over },
        },
        answer: { answer: "correct_value", types: [], tags: [] },
      });
    state.proposals = [
      correction(5, now, { date: "2025-05-01", month_only: true, amount: "980000" }),
      correction(6, now, {}),
      correction(7, bought, { kind: "known_value" }),
    ];
    state.writes["POST /api/proposals/approve"] = () => {
      state.proposals = [];
      return [200, { approved: [], not_approved: [{ id: 5, code: "value_changed" }] }];
    };
    renderPage();
    const found = within(await panel());
    const [first, same, sold] = found.getAllByRole("listitem");
    const text = (item: HTMLElement | undefined) =>
      (item?.textContent ?? "").replace(/[\u2066-\u2069]/g, "");
    expect(text(first)).toMatch(/Now: Appraisal, .*950,000.*, 01\/06\/2025/);
    expect(text(first)).toMatch(/Corrected: Appraisal, .*980,000.*, 05\/2025/);
    expect(text(first)).toContain(p.effects.correct_value);
    expect(text(same)).toContain(p.effects.correct_value_same);
    expect(text(sold)).toContain(
      `${p.effects.correct_value} ${p.effects.correct_value_no_purchase}`,
    );
    const [box] = found.getAllByRole("checkbox", { name: /A saved value of .*Home/ });
    expect(box).not.toBeChecked();
    if (box) fireEvent.click(box);
    fireEvent.click(found.getByRole("button", { name: p.approveChosen }));
    expect(await screen.findByRole("alert")).toHaveTextContent(en.data.errors.value_changed);
  });

  it("shows a new name for a tag and for the portfolio, and why one is refused", async () => {
    state.proposals = [
      proposal(5, {
        tag_name: { tag_id: 3, now: "Tech", proposed: "Big tech" },
        answer: { answer: "tag_name", types: [], tags: [] },
      }),
      proposal(6, {
        portfolio: {
          name: "Family",
          changes: [
            { field: "name", now: "Family", proposed: "Savings" },
            { field: "language", now: "he", proposed: "en" },
          ],
        },
        answer: { answer: "portfolio", types: [], tags: [] },
      }),
    ];
    state.writes["POST /api/proposals/approve"] = () => {
      state.proposals = [];
      return [200, { approved: [6], not_approved: [{ id: 5, code: "tag_exists" }] }];
    };
    renderPage();
    const found = within(await panel());
    const text = (await panel()).textContent.replace(/[\u2066-\u2069]/g, "");
    for (const words of [
      "The tag Tech",
      "call it Big tech",
      p.effects.tag_name,
      "The portfolio Family",
      "Name: Savings (now: Family)",
      "Language: English (now: Hebrew)",
      `${p.effects.portfolio_name} ${p.effects.portfolio_language}`,
    ])
      expect(text).toContain(words);
    for (const box of found.getAllByRole("checkbox")) {
      expect(box).not.toBeChecked();
      fireEvent.click(box);
    }
    fireEvent.click(found.getByRole("button", { name: p.approveChosen }));
    const said = await screen.findByRole("alert");
    expect(said).toHaveTextContent(en.data.errors.tag_exists);
    expect(said).toHaveTextContent(/The tag .*Tech/);
  });

  it("shows an address to confirm or look up, and notices to stop suggesting", async () => {
    const place = { account_id: 7, name: "Home", address: "Exampel 1, Haifa" };
    const about = (id: number, answer: string, matched: string | null) =>
      proposal(id, {
        address: { ...place, matched },
        answer: { answer, types: [], tags: [] },
      });
    state.proposals = [
      about(5, "yes", "Example 1, Haifa"),
      about(6, "no", "Example 1, Haifa"),
      about(7, "look_up", null),
      proposal(8, {
        notices: { account_id: 7, name: "Home", months: ["2023-05-01", "2023-06-01"] },
        answer: { answer: "notices", types: [], tags: [] },
      }),
    ];
    renderPage();
    const items = within(await panel())
      .getAllByRole("listitem")
      .map((item) => item.textContent.replace(/[\u2066-\u2069]/g, ""));
    const [yes, no, lookUp, notices] = items;
    for (const said of [yes, no, lookUp]) {
      expect(said).toContain("The address of Home");
      expect(said).toContain(`${p.address.typed} Exampel 1, Haifa`);
    }
    expect(yes).toContain(`${p.address.found} Example 1, Haifa`);
    expect(yes).toContain(p.address.answers.yes);
    expect(yes).toContain(p.effects.address_yes);
    expect(no).toContain(p.address.answers.no);
    expect(no).toContain(p.effects.address_no);
    expect(lookUp).not.toContain(p.address.found);
    expect(lookUp).toContain(p.address.answers.look_up);
    expect(lookUp).toContain(p.effects.address_look_up);
    expect(notices).toContain("Missing mortgage notices of Home");
    expect(notices).toMatch(/For: May 2023.*June 2023/);
    expect(notices).toContain(p.effects.notices);
  });

  const PAGE = "https://www.nadlan.gov.il/?view=address&id=123&page=deals";

  it("shows the house-price index and the link that a new property would have", async () => {
    state.proposals = [
      home(5, { country: "US", currency: "USD", house_price_index: "Springfield, MO" }),
      home(6, {
        city: "Nowhere",
        house_price_index: "national",
        nadlan_url: PAGE,
        land_parcel: "10001-20",
      }),
    ];
    renderPage();
    const text = (await panel()).textContent.replace(/[\u2066-\u2069]/g, "");
    for (const words of [
      `${p.home.fields.index_series} Springfield, MO`,
      `${p.home.fields.index_series} ${p.home.indices.national}`,
      `${p.home.fields.nadlan_page} ${PAGE}`,
      `${p.home.fields.land_parcel} 10001-20`,
      p.effects.new_property_index,
    ])
      expect(text).toContain(words);
    expect(text).not.toContain(p.effects.new_property_no_index);
    expect(within(await panel()).getByRole("link", { name: /nadlan/ })).toHaveAttribute(
      "href",
      PAGE,
    );
  });

  it("shows a house-price index and a link beside those the property has now", async () => {
    const details = (
      id: number,
      country: string,
      house_price_index: string | null,
      changes: NonNullable<Proposal["details"]>["changes"],
    ) =>
      proposal(id, {
        details: { account_id: id, name: "Home", country, changes, house_price_index },
        answer: { answer: "details", types: [], tags: [] },
      });
    state.proposals = [
      details(5, "US", "Springfield, MO", [
        { field: "index_series", now: null, proposed: "Springfield, MO" },
      ]),
      details(6, "IL", "national", [
        { field: "city", now: "Haifa", proposed: "Nowhere" },
        { field: "index_series", now: "district", proposed: "national" },
      ]),
      details(7, "IL", null, [
        { field: "nadlan_page", now: null, proposed: PAGE },
        { field: "land_parcel", now: null, proposed: "10001-20-3" },
      ]),
    ];
    renderPage();
    const text = (await panel()).textContent.replace(/[\u2066-\u2069]/g, "");
    const { indices, none } = p.home;
    for (const words of [
      `Springfield, MO (now: ${none.index_series})`,
      `${indices.national} (now: ${indices.district})`,
      `${PAGE} (now: ${none.nadlan_page})`,
      `${p.home.fields.land_parcel} 10001-20-3 (now: ${p.home.unknown})`,
      p.effects.details_index.replace("{{index}}", "Springfield, MO"),
      p.effects.details_index.replace("{{index}}", indices.national),
    ])
      expect(text).toContain(words);
    expect(text).not.toContain(p.effects.details_city);
    expect(within(await panel()).getByRole("link", { name: /nadlan/ })).toHaveAttribute(
      "href",
      PAGE,
    );
  });

  it("shows the types suggested for a file's actions", async () => {
    const unknown = [
      { raw_action: "Odd", description: null },
      { raw_action: "Odder", description: "why" },
    ];
    const file = staged({ id: 9, account_id: 1 });
    state.imports = [
      { ...file, preview: { ...(file.preview as object), unknown_actions: unknown } } as Import,
    ];
    state.proposals = [
      proposal(1, {
        actions: { import_id: 9, actions: unknown },
        answer: {
          answer: "types",
          tags: [],
          types: unknown.map((a) => ({ ...a, type: "FEE_OTHER" as const })),
        },
      }),
      proposal(2, {
        actions: { import_id: 10, actions: unknown }, // a file that isn't listed yet
        answer: { answer: "types", tags: [], types: [] },
      }),
    ];
    renderPage();
    const found = within(await card(s.action.kind));
    expect(await found.findByText(/Your assistant suggests:/)).toHaveTextContent(
      /Odd.*Odder · why/,
    );
    expect(screen.queryByRole("region", { name: p.title })).toBeNull();
  });

  it("names each file's action where several are approved at once", async () => {
    const file = (id: number, raw_action: string) => {
      const imp = staged({ id, account_id: 1 });
      const unknown = [{ raw_action, description: null }];
      const preview = { ...(imp.preview as object), unknown_actions: unknown };
      return { ...imp, preview } as Import;
    };
    state.imports = [file(9, "Odd"), file(10, "Odder")];
    state.proposals = [9, 10].map((id, i) => {
      const action = { raw_action: i === 0 ? "Odd" : "Odder", description: null };
      return proposal(id, {
        actions: { import_id: id, actions: [action] },
        answer: { answer: "types", tags: [], types: [{ ...action, type: "FEE_OTHER" }] },
      });
    });
    renderPage();
    const found = within(await panel());
    expect(found.getByRole("checkbox", { name: /What is it\? Odd / })).toBeInTheDocument();
    expect(found.getByRole("checkbox", { name: /What is it\? Odder / })).toBeInTheDocument();
  });
});

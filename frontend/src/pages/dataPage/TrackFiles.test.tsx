import { fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import type { components } from "../../api/schema";
import en from "../../i18n/en.json";
import he from "../../i18n/he.json";
import {
  failure,
  fakeApi,
  portfolioRoutes,
  PORTFOLIOS,
  renderWithProviders,
} from "../../testing/fakeApi";
import { TrackFilesSection } from "./TrackFiles";

// Data's suggestion to add the pension track files, against a stubbed API (in English).

type Suggestion = components["schemas"]["TrackFileSuggestionOut"];

const CODES = {
  list: "pension_no_track_data",
  track: "pension_track_missing",
  mix: "pension_no_track_mix",
};

function suggestion(
  missing: keyof typeof CODES,
  steps: Suggestion["steps"],
  over: Partial<Suggestion> & { name?: string } = {},
): Suggestion {
  const { name = "Fund", ...rest } = over;
  return {
    account_id: 3,
    note: { code: CODES[missing], params: { account: name }, text: "server text" },
    steps,
    track_id: null,
    track_name: null,
    report_track: null,
    tracks_url: "https://data.gov.il/he/datasets/cma/pensia-net",
    pensia_url: "https://pensyanet.cma.gov.il/",
    ...rest,
  };
}

const s = en.data.trackFiles;

/** The card's numbered steps, by their titles. */
async function stepTitles(): Promise<(string | null | undefined)[]> {
  const card = await screen.findByRole("article", { name: s.sectionTitle });
  const steps = card.querySelectorAll("ol:not(ol ol) > li");
  return [...steps].map((li) => li.querySelector("p")?.textContent);
}

function show(list: Suggestion[], routes: Record<string, unknown> = {}) {
  fakeApi(portfolioRoutes({ "/api/health/track-files": list, ...routes }));
  return renderWithProviders(<TrackFilesSection />);
}

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
});

describe("the pension track files suggestion", () => {
  it("names the list of tracks first, then the answer, then the asset mix", async () => {
    show([suggestion("list", ["tracks_csv", "answer", "mix"], { report_track: "Alpha Growth" })]);
    expect(await stepTitles()).toEqual([
      s.step.tracks_csv.title,
      s.step.answer.title,
      s.step.mix.title,
    ]);
    const card = screen.getByRole("article");
    expect(card).toHaveTextContent("Fund: tik doesn't have the list of investment tracks.");
    expect(card).toHaveTextContent(/The track in its latest yearly report: .*Alpha Growth/);
    expect(card).toHaveTextContent(s.why);
    expect(card).toHaveTextContent(s.anyOrder);
    expect(card).toHaveTextContent(s.step.answer.text);
    const list = screen.getByRole("link", { name: s.step.tracks_csv.open });
    expect(list).toHaveAttribute("href", "https://data.gov.il/he/datasets/cma/pensia-net");
    expect(list).toHaveAttribute("target", "_blank");
    const mix = screen.getByRole("link", { name: s.step.mix.open });
    expect(mix).toHaveAttribute("href", "https://pensyanet.cma.gov.il/");
    // no question to go to before the list of tracks is there
    expect(screen.queryByRole("link", { name: en.data.freshness.toQuestion })).toBeNull();
    expect(screen.queryByText(s.adminOnly)).toBeNull();
  });

  it("links to the open question once the list of tracks is there", async () => {
    show([suggestion("mix", ["answer", "mix"])]);
    expect(await stepTitles()).toEqual([s.step.answer.title, s.step.mix.title]);
    expect(screen.getByText(s.step.answer.textOpen)).toBeInTheDocument(); // nothing to wait for
    const question = document.createElement("div");
    question.id = "q-track-3";
    question.tabIndex = -1;
    question.scrollIntoView = vi.fn();
    document.body.append(question);
    const link = screen.getByRole("link", { name: en.data.freshness.toQuestion });
    expect(link).toHaveAttribute("href", "#q-track-3");
    fireEvent.click(link);
    expect(question).toHaveFocus();
    question.remove();
    expect(screen.queryByText(s.anyOrder)).toBeNull();
  });

  it("leaves only the asset mix for a linked account, with the site's own option names", async () => {
    show([suggestion("mix", ["mix"], { track_id: 71, track_name: "Alpha Growth" })]);
    expect(await stepTitles()).toEqual([s.step.mix.title]);
    const card = screen.getByRole("article");
    expect(card).toHaveTextContent(/Its track: .*Alpha Growth.* \(number 71\)\./);
    expect(screen.getByText("נתוני מסלולים")).toBeInTheDocument();
    expect(screen.getByText("סיכום לקבוצות ראשיות")).toBeInTheDocument();
    // in the order of the clicks: the XML section opens before its options are chosen
    const text = card.textContent;
    const order = ["כל הקרנות והמסלולים", "12 חודשים אחרונים", "הורדת קובץ XML", "נתוני מסלולים"];
    const at = [...order, "סיכום לקבוצות ראשיות", "הורד קובץ"].map((label) => text.indexOf(label));
    expect(at).not.toContain(-1);
    expect(at).toEqual([...at].sort((a, b) => a - b));
  });

  it("is one card for accounts in different states, each step once", async () => {
    show([
      suggestion("track", ["tracks_csv", "answer_again", "mix"], { name: "First" }),
      suggestion("mix", ["mix"], { account_id: 4, name: "Second", track_id: 72 }),
      suggestion("list", ["tracks_csv", "answer", "mix"], { account_id: 5, name: "Third" }),
    ]);
    expect(await stepTitles()).toEqual([
      s.step.tracks_csv.title,
      s.step.answer.title,
      s.step.answer_again.title,
      s.step.mix.title,
    ]);
    const card = screen.getByRole("article"); // one
    expect(card).toHaveTextContent("First: its track isn't in the list of tracks tik has.");
    expect(card).toHaveTextContent("Second: tik doesn't have the asset mix of its track.");
    expect(card).toHaveTextContent("Its track: number 72.");
    expect(card).toHaveTextContent("Third: tik doesn't have the list of investment tracks.");
    expect(card).toHaveTextContent('You answered "None of these" before.');
  });

  it("tells a manager who isn't an admin who can save the files", async () => {
    show([suggestion("mix", ["mix"])], {
      "/api/me": { id: 2, name: "Dana", email: null, is_local: false, is_admin: false },
    });
    expect(await screen.findByText(s.adminOnly)).toBeInTheDocument();
  });

  it("is worded in Hebrew too", async () => {
    window.localStorage.setItem("tik-language", "he");
    show([suggestion("list", ["tracks_csv", "answer", "mix"])]);
    const card = await screen.findByRole("article", { name: he.data.trackFiles.sectionTitle });
    expect(card).toHaveTextContent("Fund: אין ל־tik את רשימת מסלולי ההשקעה.");
    expect(card).toHaveTextContent(he.data.trackFiles.step.mix.title);
    expect(card).toHaveTextContent("רמת פירוט: נתוני מסלולים");
  });

  it("shows nothing without suggestions, on a failure, or for a viewer", async () => {
    fakeApi(portfolioRoutes({ "/api/health/track-files": [] }));
    const { unmount } = renderWithProviders(<TrackFilesSection />);
    await screen.findByText("", { selector: "body" });
    expect(screen.queryByRole("heading")).not.toBeInTheDocument();
    unmount();

    fakeApi(portfolioRoutes({ "/api/health/track-files": failure() }));
    const second = renderWithProviders(<TrackFilesSection />);
    await vi.waitFor(() => {
      expect(screen.queryByRole("heading")).not.toBeInTheDocument();
    });
    second.unmount();

    fakeApi(
      portfolioRoutes({
        "/api/portfolios": [{ ...PORTFOLIOS[0], role: "view" }],
        "/api/health/track-files": [suggestion("mix", ["mix"])],
      }),
    );
    renderWithProviders(<TrackFilesSection />);
    await vi.waitFor(() => {
      expect(screen.queryByRole("heading")).not.toBeInTheDocument();
    });
  });
});

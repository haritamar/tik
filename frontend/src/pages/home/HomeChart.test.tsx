import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import {
  failure,
  fakeApi,
  portfolioRoutes,
  renderWithProviders,
  requests,
  SERIES,
  SUMMARY,
} from "../../testing/fakeApi";
import { HomePage } from "./HomePage";

// The data starts in January 2015 (a long history), so every resolution is reachable.
const LONG = {
  ...SERIES,
  points: [
    { day: "2015-01-31", value: "1000", contributions: "1000", gain: "0" },
    ...SERIES.points,
  ],
};
const SLIDER = { name: "שווי התיק מול ההפקדות נטו לאורך זמן" };

function visit(search: string) {
  window.history.replaceState(null, "", `/${search}`);
}

function seriesRequests(): URL[] {
  return requests.filter((u) => u.pathname === "/api/analytics/value-series");
}

function lastSeries(): URL {
  const found = seriesRequests().at(-1);
  if (!found) throw new Error("no series request");
  return found;
}

async function chart() {
  const slider = await screen.findByRole("slider", SLIDER);
  slider.getBoundingClientRect = () => ({ left: 0, width: 500 }) as DOMRect;
  return slider;
}

beforeEach(() => {
  visit("");
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  visit("");
});

describe("a chart that starts later than the return beside it", () => {
  const CUT = {
    code: "history_from_price",
    params: {
      account: "Broker A",
      date: "2026-08-01",
      security_id: 12,
      security_name: "A share",
    },
    text: "x",
  };
  const note = () => document.querySelector("[data-fb='chart-shorter']");
  const total = (over: object) => ({ ...SUMMARY, total: { ...SUMMARY.total, ...over } });

  it("says from when each counts and why, over the whole range only", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": total({ since: "2025-03-10", exact_from: null }),
        "/api/analytics/value-series": { ...SERIES, problems: [CUT] },
      }),
    );
    renderWithProviders(<HomePage />);
    await waitFor(() => {
      expect(note()).toHaveTextContent(
        "התשואה על הכסף נספרת מ־10/03/2025, אבל הגרף רק מ־01/08/2026",
      );
    });
    expect(note()).toHaveTextContent("Broker A: ההיסטוריה שלו נספרת מ־01/08/2026, כי לA share");
  });

  it("says when the return's first days are estimated from statements", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": total({ since: "2025-03-10", exact_from: "2026-01-01" }),
      }),
    );
    renderWithProviders(<HomePage />);
    await waitFor(() => {
      expect(note()).toHaveTextContent("בהתחלה כהערכה לפי דוחות חודשיים");
    });
  });

  it("says nothing when both cover the same days, or over a range chosen shorter", async () => {
    fakeApi(portfolioRoutes({ "/api/analytics/summary": total({ since: SERIES.since }) }));
    const view = renderWithProviders(<HomePage />);
    await chart();
    expect(note()).toBeNull();
    view.unmount();
    visit("?range=1y");
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": total({ since: "2010-03-10" }),
        "/api/analytics/value-series": { ...LONG, since: "2015-01-01" },
      }),
    );
    renderWithProviders(<HomePage />);
    await chart();
    expect(note()).toBeNull();
  });
});

describe("Home's wealth chart range", () => {
  it("samples by the day up to a year, by the week up to five, then by the month", async () => {
    fakeApi(portfolioRoutes({ "/api/analytics/value-series": LONG }));
    renderWithProviders(<HomePage />);
    await chart();
    // All of ten years: monthly, from the first day.
    await waitFor(() => {
      expect(requests.some((u) => u.searchParams.get("freq") === "month")).toBe(true);
    });
    expect(lastSeries().searchParams.get("start")).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "שנה" }));
    await waitFor(() => {
      expect(lastSeries().searchParams.get("freq")).toBe("day");
    });
    expect(lastSeries().searchParams.get("start")).toBe("2025-11-15");

    fireEvent.click(screen.getByRole("button", { name: "3 שנים" }));
    await waitFor(() => {
      expect(lastSeries().searchParams.get("freq")).toBe("week");
    });
    expect(lastSeries().searchParams.get("start")).toBe("2023-11-15");

    fireEvent.click(screen.getByRole("button", { name: "5 שנים" }));
    await waitFor(() => {
      expect(lastSeries().searchParams.get("start")).toBe("2021-11-15");
    });
    expect(lastSeries().searchParams.get("freq")).toBe("week");
  });

  it("samples a short history by the day, from where it starts", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<HomePage />);
    await chart();
    await waitFor(() => {
      expect(lastSeries().searchParams.get("freq")).toBe("day");
    });
    expect(lastSeries().searchParams.get("start")).toBe("2026-08-01");
  });

  it("says what a point is: a day, a week ending on its Sunday, a month", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/value-series": (url: URL) => {
          const freq = url.searchParams.get("freq");
          if (freq === "week")
            return {
              ...LONG,
              points: [
                { day: "2026-11-08", value: "1", contributions: "1", gain: "0" },
                // The period's last day, a Saturday: just that day.
                { day: "2026-11-14", value: "2", contributions: "1", gain: "1" },
              ],
            };
          return LONG;
        },
      }),
    );
    renderWithProviders(<HomePage />);
    const slider = await chart();
    // Monthly ("all"): the month's end is the month; the last day is a date.
    await waitFor(() => {
      expect(slider).toHaveAttribute("aria-valuetext", expect.stringContaining("15/11/2026"));
    });
    fireEvent.keyDown(slider, { key: "Home" });
    expect(screen.getByRole("slider", SLIDER)).toHaveAttribute(
      "aria-valuetext",
      expect.stringContaining("ינואר 2015"),
    );

    fireEvent.blur(slider);
    fireEvent.click(screen.getByRole("button", { name: "3 שנים" }));
    await waitFor(() => {
      expect(lastSeries().searchParams.get("freq")).toBe("week");
    });
    const weekly = await screen.findByRole("slider", SLIDER);
    await waitFor(() => {
      expect(weekly).toHaveAttribute("aria-valuenow", "1");
    });
    fireEvent.keyDown(weekly, { key: "Home" });
    expect(weekly).toHaveAttribute(
      "aria-valuetext",
      expect.stringContaining("שבוע שנגמר ב־08/11/2026"),
    );
    fireEvent.keyDown(weekly, { key: "End" });
    expect(weekly).toHaveAttribute("aria-valuetext", expect.stringMatching(/^14\/11\/2026/));

    fireEvent.click(screen.getByRole("button", { name: "שנה" }));
    await waitFor(() => {
      expect(lastSeries().searchParams.get("freq")).toBe("day");
    });
  });
});

describe("Home's wealth chart URL state", () => {
  it("writes a preset to the URL, and back and forward keep it", async () => {
    fakeApi(portfolioRoutes({ "/api/analytics/value-series": LONG }));
    renderWithProviders(<HomePage />);
    await chart();
    fireEvent.click(screen.getByRole("button", { name: "3 שנים" }));
    expect(window.location.search).toBe("?range=3y");
    fireEvent.click(screen.getByRole("button", { name: "שנה" }));
    expect(window.location.search).toBe("?range=1y");
    act(() => {
      window.history.back();
    });
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "3 שנים" })).toHaveAttribute(
        "aria-pressed",
        "true",
      );
    });
  });

  it("opens on a preset from the URL", async () => {
    visit("?range=5y");
    fakeApi(portfolioRoutes({ "/api/analytics/value-series": LONG }));
    renderWithProviders(<HomePage />);
    await chart();
    expect(screen.getByRole("button", { name: "5 שנים" })).toHaveAttribute("aria-pressed", "true");
    await waitFor(() => {
      expect(lastSeries().searchParams.get("freq")).toBe("week");
    });
    expect(lastSeries().searchParams.get("start")).toBe("2021-11-15");
  });

  it("opens on a custom range from the URL, with its inputs", async () => {
    visit("?range=all&from=2020-01-01&to=2020-03-01");
    fakeApi(portfolioRoutes({ "/api/analytics/value-series": LONG }));
    renderWithProviders(<HomePage />);
    await chart();
    expect(screen.getByRole("button", { name: "מותאם" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByLabelText("מתאריך")).toHaveValue("2020-01-01");
    expect(screen.getByLabelText("עד תאריך")).toHaveValue("2020-03-01");
    await waitFor(() => {
      expect(lastSeries().searchParams.get("freq")).toBe("day");
    });
    expect(lastSeries().searchParams.get("start")).toBe("2020-01-01");
    expect(lastSeries().searchParams.get("end")).toBe("2020-03-01");
  });

  it("ignores a range in the URL that can't be shown", async () => {
    visit("?range=nonsense&from=2020-05-01&to=2020-01-01");
    fakeApi(portfolioRoutes({ "/api/analytics/value-series": LONG }));
    renderWithProviders(<HomePage />);
    await chart();
    expect(screen.getByRole("button", { name: "הכול" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByLabelText("מתאריך")).not.toBeInTheDocument();
  });
});

describe("Home's chart when All can't be drawn", () => {
  it("offers a retry when the whole history fails, and says when it is too short", async () => {
    fakeApi(portfolioRoutes({ "/api/analytics/value-series": () => failure() }));
    const first = renderWithProviders(<HomePage />);
    expect(await screen.findByRole("button", { name: "ניסיון חוזר" })).toBeInTheDocument();
    first.unmount();
    fakeApi(
      portfolioRoutes({
        "/api/analytics/value-series": { ...SERIES, points: SERIES.points.slice(0, 1) },
      }),
    );
    renderWithProviders(<HomePage />);
    expect(await screen.findByText("עוד אין מספיק היסטוריה לגרף.")).toBeInTheDocument();
  });
});

describe("Home's custom range", () => {
  async function custom() {
    fakeApi(portfolioRoutes({ "/api/analytics/value-series": LONG }));
    renderWithProviders(<HomePage />);
    await chart();
    await waitFor(() => {
      expect(screen.getByRole("button", { name: "מותאם" })).toBeEnabled();
    });
    fireEvent.click(screen.getByRole("button", { name: "מותאם" }));
    return { from: await screen.findByLabelText("מתאריך"), to: screen.getByLabelText("עד תאריך") };
  }

  it("starts from the range shown, and applies a valid pair", async () => {
    const { from, to } = await custom();
    expect(from).toHaveValue("2015-01-01");
    expect(to).toHaveValue("2026-11-15");
    expect(window.location.search).toBe("?range=all&from=2015-01-01&to=2026-11-15");
    fireEvent.change(from, { target: { value: "2026-01-10" } });
    await waitFor(() => {
      expect(lastSeries().searchParams.get("start")).toBe("2026-01-10");
    });
    expect(lastSeries().searchParams.get("freq")).toBe("day");
    expect(lastSeries().searchParams.get("end")).toBe("2026-11-15");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("says what is wrong with a pair, and does not apply it", async () => {
    const { from, to } = await custom();
    const before = window.location.search;
    fireEvent.change(from, { target: { value: "2026-12-01" } });
    expect(screen.getByRole("alert")).toHaveTextContent("ההתחלה חייבת להיות לפני הסוף");
    fireEvent.change(from, { target: { value: "2014-01-01" } });
    expect(screen.getByRole("alert")).toHaveTextContent(
      "התאריכים חייבים להיות בין 01/01/2015 ל־15/11/2026",
    );
    fireEvent.change(from, { target: { value: "" } });
    expect(screen.getByRole("alert")).toHaveTextContent("יש להזין שני תאריכים");
    fireEvent.change(to, { target: { value: "2027-01-01" } });
    expect(window.location.search).toBe(before);
    expect(from).toHaveAttribute("aria-invalid", "true");
    // Fixing it applies it.
    fireEvent.change(from, { target: { value: "2020-01-01" } });
    fireEvent.change(to, { target: { value: "2020-06-01" } });
    expect(window.location.search).toBe("?range=all&from=2020-01-01&to=2020-06-01");
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });
});

describe("Home's chart while a range loads", () => {
  it("keeps the same chart on screen, dimmed and busy, until the new range arrives", async () => {
    let release: () => void = () => undefined;
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    fakeApi(portfolioRoutes({ "/api/analytics/value-series": LONG }));
    // Hold back only the weekly answer.
    const answer = fetch;
    vi.stubGlobal("fetch", (request: Request) =>
      new URL(request.url).searchParams.get("freq") === "week"
        ? gate.then(() => answer(request))
        : answer(request),
    );
    renderWithProviders(<HomePage />);
    const slider = await chart();
    await waitFor(() => {
      expect(lastSeries().searchParams.get("freq")).toBe("month");
    });
    fireEvent.click(screen.getByRole("button", { name: "3 שנים" }));
    await waitFor(() => {
      expect(slider.closest("[aria-busy]")).toHaveAttribute("aria-busy", "true");
    });
    // Still the same element, with no skeleton, and marked busy.
    expect(screen.getByRole("slider", SLIDER)).toBe(slider);
    expect(slider.closest("[aria-busy]")).toHaveAttribute("aria-busy", "true");
    release();
    await waitFor(() => {
      expect(slider.closest("[aria-busy]")).toHaveAttribute("aria-busy", "false");
    });
    expect(screen.getByRole("slider", SLIDER)).toBe(slider);
  });
});

describe("Home's drag to zoom", () => {
  async function zoomed() {
    fakeApi(portfolioRoutes());
    renderWithProviders(<HomePage />);
    const slider = await chart();
    await waitFor(() => {
      expect(slider).toHaveAttribute("aria-valuenow", "3");
    });
    fireEvent.pointerDown(slider, { clientX: 170, button: 0, pointerType: "mouse" });
    fireEvent.pointerMove(slider, { clientX: 300, buttons: 1, pointerType: "mouse" });
    fireEvent.pointerUp(slider, { clientX: 450, pointerType: "mouse" });
    return slider;
  }

  it("zooms to the dragged range, refetches it, and shows a reset chip", async () => {
    await zoomed();
    expect(window.location.search).toBe("?range=all&from=2026-09-30&to=2026-11-15");
    await waitFor(() => {
      expect(lastSeries().searchParams.get("start")).toBe("2026-09-30");
    });
    expect(lastSeries().searchParams.get("end")).toBe("2026-11-15");
    expect(lastSeries().searchParams.get("freq")).toBe("day");
    expect(screen.getByRole("button", { name: "מותאם" })).toHaveAttribute("aria-pressed", "true");
    expect(await screen.findByLabelText("מתאריך")).toHaveValue("2026-09-30");
    fireEvent.click(screen.getByRole("button", { name: "איפוס הגדלה" }));
    expect(window.location.search).toBe("?range=all");
    expect(screen.queryByRole("button", { name: "איפוס הגדלה" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "הכול" })).toHaveAttribute("aria-pressed", "true");
  });

  it("resets to the preset it came from, on Escape", async () => {
    visit("?range=1y");
    await zoomed();
    expect(window.location.search).toContain("range=1y&from=");
    // An Escape from elsewhere on the page (closing some other overlay) leaves the zoom.
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(window.location.search).toContain("from=");
    fireEvent.keyDown(screen.getByRole("button", { name: "איפוס הגדלה" }), { key: "Escape" });
    expect(window.location.search).toBe("?range=1y");
    expect(screen.getByRole("button", { name: "שנה" })).toHaveAttribute("aria-pressed", "true");
    // Nothing is zoomed, so Escape has nothing to do.
    fireEvent.keyDown(screen.getByRole("button", { name: "שנה" }), { key: "Escape" });
    expect(window.location.search).toBe("?range=1y");
  });

  it("focuses the card after a zoom, so Escape works without clicking into it", async () => {
    await zoomed();
    const card = document.getElementById("home-over-time-card");
    expect(card).not.toBeNull();
    expect(document.activeElement).toBe(card);
    fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });
    await waitFor(() => {
      expect(window.location.search).toBe("?range=all");
    });
  });

  it("resets on a double-click on the chart", async () => {
    await zoomed();
    // The zoomed range is fetched, so the chart is drawn again.
    fireEvent.doubleClick(await screen.findByRole("slider", SLIDER));
    await waitFor(() => {
      expect(window.location.search).toBe("?range=all");
    });
  });

  it("leaves Escape alone while the date fields have it, or a drag is being cancelled", async () => {
    await zoomed();
    const from = await screen.findByLabelText("מתאריך");
    fireEvent.keyDown(from, { key: "Escape" });
    expect(window.location.search).toContain("from=");
    const slider = await screen.findByRole("slider", SLIDER);
    slider.getBoundingClientRect = () => ({ left: 0, width: 500 }) as DOMRect;
    fireEvent.pointerDown(slider, { clientX: 10, button: 0, pointerType: "mouse" });
    fireEvent.pointerMove(slider, { clientX: 300, buttons: 1, pointerType: "mouse" });
    fireEvent.keyDown(slider, { key: "Escape" });
    expect(window.location.search).toContain("from=");
    fireEvent.keyDown(slider, { key: "Escape" });
    expect(window.location.search).toBe("?range=all");
  });

  it("does not zoom on touch, and does on a short plain click", async () => {
    fakeApi(portfolioRoutes());
    renderWithProviders(<HomePage />);
    const slider = await chart();
    await waitFor(() => {
      expect(slider).toHaveAttribute("aria-valuenow", "3");
    });
    fireEvent.pointerDown(slider, { clientX: 10, button: 0, pointerType: "touch" });
    fireEvent.pointerMove(slider, { clientX: 400, buttons: 1, pointerType: "touch" });
    fireEvent.pointerUp(slider, { clientX: 400, pointerType: "touch" });
    expect(window.location.search).toBe("");
    fireEvent.pointerDown(slider, { clientX: 10, button: 0, pointerType: "mouse" });
    fireEvent.pointerUp(slider, { clientX: 10, pointerType: "mouse" });
    expect(window.location.search).toBe("");
    expect(screen.queryByRole("button", { name: "איפוס הגדלה" })).not.toBeInTheDocument();
  });
});

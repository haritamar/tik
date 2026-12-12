import { fireEvent, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "./api/client";
import { AllocationPage } from "./pages/allocation/AllocationPage";
import { CostsPage } from "./pages/costs/CostsPage";
import { HomePage } from "./pages/home/HomePage";
import { ReturnsPage } from "./pages/returns/ReturnsPage";
import {
  ALLOCATION,
  COSTS,
  fakeApi,
  portfolioRoutes,
  renderWithProviders,
  RETURNS,
  SERIES,
  SUMMARY,
} from "./testing/fakeApi";

// A pension account estimated from its investment track says "estimated to <month>" where it
// used to say "computed to <date>", and the figures that count it carry a footnote.

const ESTIMATE = {
  account_id: 2,
  after: "2026-06-30",
  start: "2026-07-01",
  to: "2026-09-30",
  track_id: 71,
  track_name: "Alpha",
};
const NOTE = "מוערך עד 09/2026";
const FOOT = /מוערך: אחרי הדוח האחרון/;

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
});

describe("an estimated pension account", () => {
  it("is labelled in Home's breakdown and chart, and not as computed to a date", async () => {
    const [first, second] = SUMMARY.lines;
    if (!first || !second) throw new Error("lines");
    fakeApi(
      portfolioRoutes({
        "/api/analytics/summary": {
          ...SUMMARY,
          lines: [first, { ...second, estimate: ESTIMATE }],
        },
        "/api/analytics/value-series": { ...SERIES, estimates: [ESTIMATE] },
      }),
    );
    renderWithProviders(<HomePage />);
    const table = await screen.findByRole("region", { name: "פירוט" });
    fireEvent.click(await within(table).findByRole("button", { name: /חיסכון פנסיוני/ }));
    expect(await screen.findByText(NOTE)).toBeInTheDocument();
    // No account is "computed to an earlier date": the estimate says what it is.
    expect(screen.queryByText(/חשבון אחד שחושב עד תאריך מוקדם/)).not.toBeInTheDocument();
    expect(screen.getAllByText(FOOT).length).toBeGreaterThanOrEqual(2);
  });

  it("is labelled in Returns", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/returns": {
          ...RETURNS,
          all_time: RETURNS.all_time.map((r) =>
            r.account_id === 2 ? { ...r, estimate: ESTIMATE } : r,
          ),
        },
      }),
    );
    renderWithProviders(<ReturnsPage />);
    expect((await screen.findAllByText(NOTE)).length).toBeGreaterThan(0);
    expect(screen.getAllByText(FOOT).length).toBeGreaterThan(0);
  });

  it("is labelled in Allocation, with the footnote", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/analytics/allocation": { ...ALLOCATION, estimates: [ESTIMATE] },
        "/api/analytics/summary": {
          ...SUMMARY,
          lines: SUMMARY.lines.map((l) => (l.account_id === 2 ? { ...l, estimate: ESTIMATE } : l)),
        },
      }),
    );
    renderWithProviders(<AllocationPage />);
    expect(await screen.findByText(FOOT)).toBeInTheDocument();
  });

  it("puts the footnote under Costs", async () => {
    fakeApi(portfolioRoutes({ "/api/analytics/costs": { ...COSTS, estimates: [ESTIMATE] } }));
    renderWithProviders(<CostsPage />);
    expect(await screen.findByText(FOOT)).toBeInTheDocument();
  });
});

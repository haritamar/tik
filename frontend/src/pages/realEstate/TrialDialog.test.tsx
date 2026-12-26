import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { media } from "../../setupTests";
import {
  FLAT,
  FLAT_FIGURES,
  portfolioRoutes,
  PORTFOLIOS,
  renderWithProviders,
  ret,
} from "../../testing/fakeApi";
import type { Property, PropertyFigures, PropertyTrial } from "./realEstateApi";
import { RealEstatePage } from "./RealEstatePage";
import { percentOf } from "./TrialDialog";

const FOUND: PropertyTrial = {
  end: "2026-11-15",
  day: "2022-03-01",
  amount: "1000000",
  gain_on_day: "100000",
  now: { value: "1120000", equity: "620000", xirr: ret(0.067), net_worth: "3000000" },
  trial: { value: "1244400", equity: "744400", xirr: ret(0.08), net_worth: "3124400" },
  difference: { value: "124400", equity: "124400", xirr: 0.013, net_worth: "124400" },
  points: [
    { day: "2022-03-01", now: "900000", trial: "1000000" },
    { day: "2026-11-15", now: "1120000", trial: "1244400" },
  ],
};

const sent: { path: string; body: unknown }[] = [];

/** Answers GETs from the invented portfolio, and a trial with `found` (or an error's code). */
function serve(
  found: PropertyTrial | string,
  {
    property = FLAT,
    figures = [FLAT_FIGURES],
    role = "manage",
  }: { property?: Property; figures?: PropertyFigures[]; role?: "manage" | "view" } = {},
) {
  sent.length = 0;
  const routes = portfolioRoutes({
    "/api/portfolios": [{ ...PORTFOLIOS[0], role }],
    "/api/properties": [property],
    "/api/analytics/properties": {
      ...{ end: "2026-11-15", value: "1120000", owed: "0", equity: "1120000" },
      ...{ left_out: [], properties: figures },
    },
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      const json = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        });
      if (request.method === "GET") return json(routes[path] ?? null);
      sent.push({ path, body: await request.json() });
      return typeof found === "string"
        ? json({ code: found, message: "x", details: {} }, 422)
        : json(found);
    }),
  );
}

async function open() {
  renderWithProviders(<RealEstatePage />);
  fireEvent.click(
    await screen.findByRole("button", { name: "What if The flat had another value" }),
  );
  return screen.findByRole("dialog");
}

const type = (label: RegExp, value: string) => {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
};
const show = () => {
  fireEvent.click(screen.getByRole("button", { name: "Show the trial" }));
};
const rowsOf = (dialog: HTMLElement) =>
  within(dialog)
    .getAllByRole("row")
    .map((r) => r.textContent);

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
});

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

describe("trying another value", () => {
  it("shows the figures now, in the trial and the difference", async () => {
    serve(FOUND);
    const dialog = await open();
    expect(dialog).toHaveTextContent("Nothing is saved");
    expect(screen.getByLabelText(/Date/)).toHaveValue("2026-11-15"); // the figures' last day
    type(/Date/, "2022-03-01");
    type(/Value \(₪\)/, "1,000,000");
    show();
    await screen.findByText("Trial: a value of ₪1,000,000 on 01/03/2022");
    expect(sent).toEqual([
      { path: "/api/properties/5/trial", body: { day: "2022-03-01", amount: "1000000" } },
    ]);
    expect(rowsOf(dialog)).toEqual([
      "NowTrialDifference",
      "Estimated value today₪1,120,000₪1,244,400+₪124,400",
      "Your equity₪620,000₪744,400+₪124,400",
      "XIRR since 03/2022+6.7%+8.0%+1.3 points",
      "Net worth₪3,000,000₪3,124,400+₪124,400",
    ]);
    expect(dialog).toHaveTextContent("₪100,000 is a gain of the day you bought it");
    expect(
      within(dialog).getByRole("slider", {
        name: "The property's value now and in the trial, over time",
      }),
    ).toHaveAttribute("aria-valuetext", "15/11/2026, Trial ₪1,244,400, Now ₪1,120,000");

    // The flat has a value entered later, which decides today's.
    expect(dialog).toHaveTextContent("Today's value rests on the one entered for");

    // Other input: what was worked out no longer holds.
    type(/Value \(₪\)/, "1100000");
    expect(within(dialog).queryByRole("table")).not.toBeInTheDocument();
  });

  it("takes how far below the market the price was", async () => {
    serve({ ...FOUND, gain_on_day: "-5000" });
    const dialog = await open();
    fireEvent.click(screen.getByRole("radio", { name: "A purchase below the market price" }));
    show();
    expect(dialog).toHaveTextContent("Enter a percentage above 0 and below 100");
    type(/How far below/, "7.5%");
    show();
    expect(await screen.findByText(/₪5,000 is a loss of the day you bought it/)).toBeVisible();
    expect(sent.map((s) => s.body)).toEqual([{ below_market: "7.5" }]);
  });

  it("offers only a value where the price isn't known", async () => {
    const known = FLAT.values.map((v) => ({ ...v, kind: "known_value" as const }));
    serve({ ...FOUND, gain_on_day: null }, { property: { ...FLAT, values: known } });
    const dialog = await open();
    expect(within(dialog).queryByRole("radio")).not.toBeInTheDocument();
  });

  it("refuses a day outside its history and says why the server refused", async () => {
    serve("bad_amount");
    const dialog = await open();
    show();
    expect(dialog).toHaveTextContent("Enter a positive amount");
    type(/Value \(₪\)/, "1000000");
    for (const day of ["2022-02-28", "2026-11-16"]) {
      type(/Date/, day);
      show();
      expect(dialog).toHaveTextContent("Choose a date from 01/03/2022 to 15/11/2026.");
    }
    expect(sent).toEqual([]);
    type(/Date/, "2024-01-01");
    show();
    expect(await screen.findByRole("alert")).toHaveTextContent("An amount isn't valid");
  });

  it("says that a trial failed, not that nothing was saved", async () => {
    serve("something_new");
    await open();
    type(/Value \(₪\)/, "1000000");
    show();
    expect(await screen.findByRole("alert")).toHaveTextContent("The trial couldn't be worked out");
  });

  it("says why a home lived in has no XIRR", async () => {
    const none = { xirr: null };
    serve(
      {
        ...FOUND,
        now: { ...FOUND.now, ...none },
        trial: { ...FOUND.trial, ...none },
        difference: { ...FOUND.difference, ...none },
      },
      { property: { ...FLAT, occupancy: "lived_in" } },
    );
    const dialog = await open();
    type(/Value \(₪\)/, "1000000");
    show();
    await within(dialog).findByRole("table");
    expect(rowsOf(dialog)).toHaveLength(4);
    expect(dialog).toHaveTextContent("isn't recorded, so it has no XIRR");
  });

  it("says what isn't known, on a phone with each figure's name over its values", async () => {
    media.phoneWidth = true;
    const nothing = { equity: null, xirr: null, net_worth: null };
    serve({
      ...FOUND,
      now: { ...FOUND.now, ...nothing },
      trial: { ...FOUND.trial, ...nothing },
      difference: { ...FOUND.difference, ...nothing },
    });
    const dialog = await open();
    type(/Value \(₪\)/, "1000000");
    show();
    await within(dialog).findByRole("table");
    expect(rowsOf(dialog)).toContain("₪1,120,000₪1,244,400+₪124,400");
    expect(rowsOf(dialog).filter((r) => r === "———")).toHaveLength(3);
    expect(dialog).toHaveTextContent("can't be worked out from what is recorded");
    expect(dialog).toHaveTextContent("What is owed on it isn't known yet");
    expect(dialog).not.toHaveTextContent("exchange rate");
  });

  it("says that a property without an exchange rate isn't in net worth", async () => {
    const none = { net_worth: null };
    serve({
      ...FOUND,
      now: { ...FOUND.now, ...none },
      trial: { ...FOUND.trial, ...none },
      difference: { ...FOUND.difference, ...none },
    });
    const dialog = await open();
    type(/Value \(₪\)/, "1000000");
    show();
    await within(dialog).findByRole("table");
    expect(dialog).toHaveTextContent("because an exchange rate is missing");
  });

  it("is the last action of a manager, the only one of a viewer, and needs figures", async () => {
    serve(FOUND, { role: "view" });
    const { unmount } = renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(within(card).getByRole("button", { name: /What if/ })).toBeVisible();
    expect(within(card).queryByRole("button", { name: /Edit/ })).not.toBeInTheDocument();
    unmount();

    serve(FOUND, { figures: [] }); // it starts only after the figures' last day
    renderWithProviders(<RealEstatePage />);
    await waitFor(() => {
      expect(screen.getByRole("button", { name: /Edit the details/ })).toBeVisible();
    });
    expect(screen.queryByRole("button", { name: /What if/ })).not.toBeInTheDocument();
  });
});

describe("percentOf", () => {
  it.each([
    ["7.5%", "7.5"],
    [" 12 ", "12"],
    ["0", null],
    ["100", null],
    ["-5", null],
    ["1.234", null],
    ["", null],
  ])("reads %j as %j", (text, read) => {
    expect(percentOf(text)).toBe(read);
  });
});

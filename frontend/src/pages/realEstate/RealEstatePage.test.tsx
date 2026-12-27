import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { media } from "../../setupTests";
import {
  FLAT,
  FLAT_FIGURES,
  PLACES,
  portfolioRoutes,
  PORTFOLIOS,
  renderWithProviders,
  ret,
  TYPED,
} from "../../testing/fakeApi";
import { missingOf, missingStatements } from "./PropertyCard";
import { amountOf, type Property, type PropertyFigures, startOf } from "./realEstateApi";
import { RealEstatePage } from "./RealEstatePage";

const sent: { method: string; path: string; body: unknown }[] = [];

/** Answers GETs from the invented portfolio, and every change with `change` (an error's code). */
function serve(
  properties: Property[],
  figures: PropertyFigures[],
  {
    role = "manage",
    change,
    leftOut = [],
    owed = "0",
    equity = "1120000",
  }: {
    role?: "manage" | "view";
    change?: string[];
    leftOut?: number[];
    owed?: string;
    equity?: string;
  } = {},
) {
  sent.length = 0;
  const codes = [...(change ?? [])];
  const routes = portfolioRoutes({
    "/api/portfolios": [{ ...PORTFOLIOS[0], role }],
    "/api/properties": properties,
    "/api/analytics/properties": {
      end: "2026-11-15",
      value: "1120000",
      owed,
      equity,
      left_out: leftOut,
      properties: figures,
    },
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const { pathname: path, search } = new URL(request.url);
      const json = (body: unknown, status: number) =>
        new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        });
      if (request.method !== "GET") {
        const text = await request.text();
        const body: unknown = text === "" ? null : JSON.parse(text);
        sent.push({ method: request.method, path: path + search, body });
        const code = codes.shift();
        return code
          ? json({ code, message: "x", details: {} }, 422)
          : json(FLAT, request.method === "POST" ? 201 : 200);
      }
      const found = routes[path];
      return found === undefined
        ? json({ code: "not_found", message: "x", details: {} }, 404)
        : json(found, 200);
    }),
  );
}

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
});

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

const LIVED_IN: Property = { ...FLAT, account_id: 6, name: "Home", occupancy: "lived_in" };
const LIVED_IN_FIGURES: PropertyFigures = {
  ...FLAT_FIGURES,
  account_id: 6,
  xirr: null,
  net_rent: null,
  periods: FLAT_FIGURES.periods.map((p) => ({
    ...p,
    net_rent: null,
    income: null,
    total: null,
    yield_on_cost: null,
  })),
};

type Estimate = NonNullable<Property["estimate"]>;
const OWED = { owed: "500000", equity: "620000", mortgage_as_of: "2025-12-31" };
const NOTHING_OWED = { owed: "0", equity: "1120000", mortgage_as_of: null };

/** The flat with a mortgage, by its last statement. */
function mortgaged(over: Partial<Estimate> = {}, owed: Partial<Estimate> = OWED): Property {
  const estimate = FLAT.estimate && { ...FLAT.estimate, ...owed, ...over };
  return { ...FLAT, has_mortgage: true, estimate };
}

const CASH = {
  start: "2025-01-01",
  end: "2025-12-31",
  net_rent: "36000",
  paid: "30000",
  left: "6000",
  own_money: "430000",
  rate: 0.014,
};
const MORTGAGED_FIGURES: PropertyFigures = {
  ...FLAT_FIGURES,
  owed_ils: "500000",
  equity_ils: "620000",
  cash_on_cash: CASH,
};

const tiles = () =>
  [...document.querySelectorAll('[data-fb="kpi"]')].map((tile) => tile.textContent);

describe("the Real estate page", () => {
  it("shows a property's value, its XIRR and its return by year", async () => {
    serve([FLAT], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(card).toHaveTextContent("Example 1, Haifa · Rented out");
    expect(card).toHaveTextContent("₪1,120,000");
    expect(card).toHaveTextContent("Likely between ₪1,064,000 and ₪1,176,000.");
    expect(card).toHaveTextContent("district house-price index of 09/2026");
    expect(card).toHaveTextContent("The manager also holds ₪2,500 for you.");
    expect(card).toHaveTextContent("XIRR since 03/2022+6.7%");

    const table = within(card).getByRole("table");
    expect(within(table).getByRole("columnheader", { name: /Capital return/ })).toHaveTextContent(
      "Capital return (estimated)",
    );
    expect(within(table).getByRole("columnheader", { name: /Total/ })).not.toHaveTextContent(
      "estimated",
    );
    const rows = within(table)
      .getAllByRole("row")
      .map((r) => r.textContent);
    expect(rows).toHaveLength(7); // the header, five years, and since the purchase
    expect(rows[1]).toContain("2026 to");
    expect(rows[2]).toBe("2025+3.6%+4.5%+8.1%₪36,000+₪45,0003.9%");
    expect(rows[5]).toContain("-₪30,000after ₪930,000 you put in");
    // Amounts and the XIRR, never a sum of the years' percentages.
    expect(rows[6]).toBe("Since 03/2022XIRR +6.7%₪175,000+₪190,000after ₪930,000 you put in");
    expect(card).toHaveTextContent("as if it was bought without a loan");
    expect(card).not.toHaveTextContent(/income tax/i);
    fireEvent.click(within(card).getByRole("button", { name: "What the columns mean" }));
    expect(within(card).getByText(/never counts mortgage interest/)).toBeVisible();
  });

  it("shows the income tax beside the net rent, which is before it", async () => {
    const taxed = (tax: string | null) => (p: PropertyFigures["periods"][number]) =>
      p.start === "2025-01-01"
        ? { ...p, income_tax: "3600" }
        : p.start === "2024-01-01"
          ? { ...p, income_tax: tax }
          : p;
    const figures = {
      ...FLAT_FIGURES,
      income_tax: "3100",
      periods: FLAT_FIGURES.periods.map(taxed("-500")),
    };
    serve([FLAT], [figures]);
    const { unmount } = renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    const rows = within(card)
      .getAllByRole("row")
      .map((r) => r.textContent);
    expect(rows[2]).toContain("₪36,000before ₪3,600 of income tax");
    expect(rows[3]).toContain("₪36,000before ₪500 of income tax refunded");
    expect(rows[4]).not.toContain("income tax");
    expect(rows[6]).toContain("₪175,000before ₪3,100 of income tax");
    expect(card).toHaveTextContent("only the XIRR is after the income tax");
    unmount();

    serve([FLAT], [{ ...figures, xirr: null }]);
    renderWithProviders(<RealEstatePage />);
    const without = await screen.findByRole("region", { name: "The flat" });
    expect(without).toHaveTextContent("These figures are before the income tax.");
    expect(without).not.toHaveTextContent("only the XIRR");
  });

  it("leaves out amounts whose exchange rate is missing, and says so", async () => {
    const unknown = { put_in: null, change: null, net_rent: null, income_tax: null };
    const figures: PropertyFigures = {
      ...FLAT_FIGURES,
      ...unknown,
      purchase_costs: null,
      costs_in_rows: true,
      missing_rate: true,
      periods: FLAT_FIGURES.periods.map((p) =>
        p.start === "2025-01-01" ? { ...p, ...unknown } : p,
      ),
    };
    serve([FLAT], [figures]);
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(card).toHaveTextContent("something was paid in shekels, and there is no exchange rate");
    const rows = within(card).getAllByRole("row");
    for (const row of [rows[2], rows[6]])
      expect(within(row as HTMLElement).getAllByText("—")).toHaveLength(2);
    expect(missingOf(FLAT, figures, "2026-11-15")).not.toContain("costs");
    fireEvent.click(screen.getByRole("button", { name: /Edit the details/ }));
    expect(await screen.findByRole("dialog")).toHaveTextContent("Their total isn't known");
  });

  it("shows only the capital return of a home its owner lives in", async () => {
    serve([LIVED_IN], [LIVED_IN_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "Home" });
    const headers = within(card)
      .getAllByRole("columnheader")
      .map((h) => h.textContent);
    expect(headers).toEqual(["Year", "Capital return (estimated)", "Change in value"]);
    expect(card).toHaveTextContent("it has no XIRR");
    expect(card).not.toHaveTextContent("XIRR since");
  });

  it("shows what is owed, the equity and the cash left once a mortgage statement is in", async () => {
    serve([mortgaged({ mortgage_known_from: "2024-01-01" })], [MORTGAGED_FIGURES], {
      owed: "500000",
      equity: "620000",
    });
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(tiles()).toEqual([
      "Estimated value of all properties₪1,120,0001 property, at its estimated value today.",
      "Owed on mortgages₪500,000By the banks' latest yearly statements.",
      expect.stringContaining("Your equity₪620,000The value less"),
    ]);
    expect(card).toHaveTextContent("Mortgage left₪500,000By the bank's statement of 31/12/2025.");
    expect(card).toHaveTextContent("Your equity₪620,000");
    expect(card).not.toHaveTextContent("Still owed on its mortgage");
    expect(card).toHaveTextContent("Its figures start on 01/01/2024");
    expect(card).not.toHaveTextContent("before the mortgage");
    expect(card).toHaveTextContent("on your own money, after the mortgage");
    expect(within(card).getByRole("heading", { name: "Cash on cash, 2025" })).toBeVisible();
    expect(card).toHaveTextContent(
      "Net rent of ₪36,000, less ₪30,000 of mortgage payments, left you ₪6,000. " +
        "That is 1.4% of the ₪430,000 of your own money in it.",
    );
    expect(card).not.toHaveTextContent(/income tax/i);
  });

  it.each([
    ["2025-01-01", true],
    ["2024-01-01", false],
  ])("says a year's cash is before its income tax: paid in %s", async (year, said) => {
    const periods = MORTGAGED_FIGURES.periods.map((p) =>
      p.start === year ? { ...p, income_tax: "3600" } : p,
    );
    serve([mortgaged()], [{ ...MORTGAGED_FIGURES, income_tax: "3600", periods }]);
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    const line = "of your own money in it. This is before the income tax.";
    if (said) expect(card).toHaveTextContent(line);
    else expect(card).not.toHaveTextContent(line);
  });

  it.each([
    [{ left: "-6000", rate: -0.014 }, "left you ₪6,000 short. That is -1.4% of the"],
    [{ own_money: null, rate: null }, "Its share of your own money isn't shown"],
    [{ own_money: "0", rate: null }, "the whole purchase was borrowed"],
  ])("says a year's cash that fell short, or has no share: %j", async (over, said) => {
    const cash = { ...CASH, ...over, start: "2025-03-01" };
    serve([mortgaged()], [{ ...MORTGAGED_FIGURES, cash_on_cash: cash }]);
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(card).toHaveTextContent(said);
    expect(within(card).getByRole("heading", { name: /^Cash on cash, 2025 from/ })).toBeVisible();
  });

  it("names the properties whose mortgage isn't counted", async () => {
    const waits = { ...mortgaged({ before_mortgage: true }, NOTHING_OWED), name: "Waits" };
    const unknown = { ...mortgaged({ owed: null, equity: null }), account_id: 8, name: "New" };
    serve([waits, unknown], [FLAT_FIGURES, { ...FLAT_FIGURES, account_id: 8, equity_ils: null }]);
    renderWithProviders(<RealEstatePage />);
    await screen.findByRole("region", { name: "Waits" });
    const [, owed, equity] = tiles();
    expect(owed).toContain("Owed on mortgages—");
    expect(owed).toContain("Without the mortgage of Waits:");
    expect(owed).toContain("Without New: what is owed on it isn't known yet");
    expect(equity).toContain("₪1,120,000");
  });

  it("has no mortgage tiles without a mortgage, or once it is paid off", async () => {
    serve([mortgaged({ owed: "0", equity: "1120000" })], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(tiles()).toHaveLength(1);
    expect(card).not.toHaveTextContent("Mortgage left");
  });

  it("shows a property in dollars in both currencies, and says what it can't", async () => {
    const estimate = FLAT.estimate && {
      ...FLAT.estimate,
      currency: "USD",
      before_mortgage: true,
    };
    const abroad: Property = {
      ...FLAT,
      country: "US",
      currency: "USD",
      has_mortgage: true,
      estimate,
    };
    const figures: PropertyFigures = {
      ...FLAT_FIGURES,
      held: "-400",
      xirr: ret(0.02, false),
      xirr_ils: ret(0.055),
      periods: FLAT_FIGURES.periods.map((p) => ({ ...p, total_ils: 0.12 })),
    };
    const other: Property = { ...abroad, account_id: 7, name: "Other" };
    const none = { ...figures, account_id: 7, value_ils: null, xirr: ret(null), xirr_ils: null };
    serve([abroad, other], [figures, none], { leftOut: [7] });
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(card).toHaveTextContent("In shekels: +5.5%. The difference is the exchange rate.");
    expect(card).toHaveTextContent("before the mortgage");
    expect(card).toHaveTextContent("not annualized");
    expect(card).toHaveTextContent("The manager is owed $400.");
    expect(within(card).getAllByText("+12.0%")).toHaveLength(5);
    const second = screen.getByRole("region", { name: "Other" });
    expect(second).toHaveTextContent("There is no figure in shekels");
    expect(second).toHaveTextContent("It can't be worked out");
    expect(tiles()[0]).toContain("1 property");
    expect(screen.getByText(/an exchange rate is missing/)).toHaveTextContent("Without Other");
  });

  it("on a phone: the latest years, and the other properties short until opened", async () => {
    media.phoneWidth = true;
    const home = { ...mortgaged(), account_id: 6, name: "Home", occupancy: "lived_in" as const };
    serve([FLAT, home], [FLAT_FIGURES, LIVED_IN_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    const years = within(card).getByRole("list");
    expect(within(years).getAllByRole("listitem")).toHaveLength(4);
    fireEvent.click(within(card).getByRole("button", { name: "Show 2 earlier years" }));
    expect(within(years).getAllByRole("listitem")).toHaveLength(6);

    const second = screen.getByRole("region", { name: "Home" });
    expect(second).toHaveTextContent("₪1,120,000Mortgage left₪500,000Your equity₪620,000Show");
    expect(second).not.toHaveTextContent("Return by year");
    fireEvent.click(within(second).getByRole("button", { name: "Show the details of Home" }));
    expect(second).toHaveTextContent("Return by year");
    fireEvent.click(within(second).getByRole("button", { name: "Hide the details of Home" }));
    expect(second).not.toHaveTextContent("Return by year");
  });

  it("gives a viewer no actions", async () => {
    serve([{ ...FLAT, has_mortgage: null }], [FLAT_FIGURES], { role: "view" });
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(card).not.toHaveTextContent("What would make these figures better");
    expect(screen.queryByRole("button", { name: /Add property|Enter a value|Edit/ })).toBeNull();
  });
});

describe("what is missing", () => {
  it("names each thing once, and nothing when all is there", () => {
    expect(missingOf(FLAT, FLAT_FIGURES, "2026-11-15")).toEqual([]);
    const bare: Property = {
      ...FLAT,
      index_series: null,
      has_mortgage: null,
      values: [
        {
          id: 2,
          date: "2026-05-20",
          month_only: false,
          amount: "1100000",
          kind: "known_value",
          ...TYPED,
        },
      ],
    };
    expect(missingOf(bare, { ...FLAT_FIGURES, last_rent: null }, "2027-05-21")).toEqual([
      "purchase",
      "city",
      "value",
      "rent",
      "mortgage",
    ]);
    expect(missingOf(bare, undefined, "2027-05-20")).toEqual(["purchase", "city", "mortgage"]);
    const abroad = { ...FLAT, country: "US", index_series: null };
    expect(missingOf(abroad, { ...FLAT_FIGURES, purchase_costs: "0" }, "2026-11-15")).toEqual([
      "costs",
      "area",
    ]);
  });

  it("names the mortgage statements that aren't in, up to the last year that ended", () => {
    const before = mortgaged({ before_mortgage: true }, NOTHING_OWED);
    expect(missingOf(before, FLAT_FIGURES, "2026-11-15")).toEqual(["statement"]);
    const late = mortgaged({ mortgage_as_of: "2023-12-31", mortgage_missing_years: [2021] });
    expect(missingStatements(late, "2026-11-15")).toEqual([2021, 2024, 2025]);
    expect(missingOf(late, FLAT_FIGURES, "2026-11-15")).toEqual(["statements"]);
    expect(missingOf({ ...late, has_mortgage: null }, FLAT_FIGURES, "2026-11-15")).toEqual([
      "statements",
    ]);
    const paidOff = mortgaged({ mortgage_as_of: "2023-12-31", owed: "0" });
    expect(missingOf(paidOff, FLAT_FIGURES, "2026-11-15")).toEqual([]);
    expect(missingOf(mortgaged(), FLAT_FIGURES, "2026-11-15")).toEqual([]);
    expect(missingOf(mortgaged(), FLAT_FIGURES, "2025-11-15")).toEqual([]);
  });

  it("leads to Data for a missing mortgage statement", async () => {
    serve([mortgaged({ mortgage_as_of: "2019-12-31" })], [MORTGAGED_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(
      within(card).getByRole("link", { name: /mortgage statements for 2020, 2021/ }),
    ).toHaveAttribute("href", "#/data");
  });

  it("opens the form or the values, or leads to Data", async () => {
    serve(
      [{ ...FLAT, has_mortgage: null }],
      [{ ...FLAT_FIGURES, last_rent: null, purchase_costs: "0" }],
    );
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(within(card).getByRole("link", { name: /The rent and the costs/ })).toHaveAttribute(
      "href",
      "#/data",
    );
    expect(card).toHaveTextContent("No rent is recorded");
    fireEvent.click(within(card).getByRole("button", { name: /Whether it has a mortgage/ }));
    expect(await screen.findByRole("dialog", { name: "Edit property" })).toBeInTheDocument();
  });
});

const type = (box: HTMLElement, label: RegExp, value: string) => {
  fireEvent.change(within(box).getByLabelText(label), { target: { value } });
};

describe("the form", () => {
  it("adds a property from an empty page, once what is required is there", async () => {
    serve([], []);
    renderWithProviders(<RealEstatePage />);
    expect(await screen.findByText(/No properties yet/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Add property" }));
    const box = await screen.findByRole("dialog", { name: "Add property" });
    for (const radio of within(box).getAllByRole("radio")) expect(radio).not.toBeChecked();
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    expect(within(box).getByText("Enter a name.")).toBeInTheDocument();
    expect(within(box).getByText("Choose how it is used.")).toBeInTheDocument();
    expect(within(box).getByText("Choose one.")).toBeInTheDocument();
    expect(sent).toEqual([]);

    type(box, /^Name/, " New flat ");
    fireEvent.click(within(box).getByRole("radio", { name: "Rented out" }));
    fireEvent.click(within(box).getByRole("radio", { name: /When I bought it/ }));
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    expect(within(box).getByText(/Enter a date/)).toBeInTheDocument();
    type(box, /^Purchase date/, "2020-05-10");
    fireEvent.click(within(box).getByRole("checkbox", { name: /only know the month/ }));
    type(box, /^Purchase price/, "1,250,000");
    type(box, /^Amount of cost 1/, "40000.50");
    type(box, /^Street/, "Example 2");
    type(box, /^What it is worth now/, "1400000");
    type(box, /^As of/, "2024-02-03");
    type(box, /^Is there a mortgage/, "yes");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(sent).toEqual([
      {
        method: "POST",
        path: "/api/properties",
        body: {
          name: "New flat",
          country: "IL",
          occupancy: "rented",
          city: null,
          street: "Example 2",
          area_sqm: null,
          has_mortgage: true,
          nadlan_link: null,
          land_parcel: null,
          costs: [{ amount: "40000.50", date: null, kind: null }],
          first_value: {
            date: "2020-05-10",
            month_only: true,
            amount: "1250000",
            kind: "purchase",
          },
          current_value: {
            date: "2024-02-03",
            month_only: false,
            amount: "1400000",
            kind: "known_value",
          },
        },
      },
    ]);
  });

  it("offers the national index for a city tik doesn't know", async () => {
    serve([], [], { change: ["unknown_city"] });
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: "Add property" }));
    const box = await screen.findByRole("dialog");
    type(box, /^Name/, "Far");
    fireEvent.click(within(box).getByRole("radio", { name: "Lived in" }));
    fireEvent.click(within(box).getByRole("radio", { name: /What it was worth/ }));
    type(box, /^Date/, "2020-05-10");
    type(box, /^What it was worth \(/, "900000");
    expect(within(box).queryByLabelText(/^Costs of buying/)).not.toBeInTheDocument();
    fireEvent.change(within(box).getByRole("combobox", { name: "City" }), {
      target: { value: "Nowhere" },
    });
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    expect(await within(box).findByRole("alert")).toHaveTextContent("tik doesn't know this city");
    fireEvent.click(await within(box).findByRole("button", { name: /national index/ }));
    expect(within(box).queryByRole("alert")).not.toBeInTheDocument();
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent).toHaveLength(2);
    });
    expect(sent[0]?.body).not.toHaveProperty("index_series");
    expect(sent[1]?.body).toMatchObject({
      city: "Nowhere",
      index_series: PLACES.national,
      first_value: { kind: "known_value" },
    });
    expect(sent[1]?.body).not.toHaveProperty("costs");
  });

  it("chooses an area in the United States", async () => {
    serve([], []);
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: "Add property" }));
    const box = await screen.findByRole("dialog");
    type(box, /^Name/, "Abroad");
    type(box, /^Country/, "US");
    fireEvent.click(within(box).getByRole("radio", { name: "Rented out" }));
    fireEvent.click(within(box).getByRole("radio", { name: /When I bought it/ }));
    type(box, /^Purchase date/, "2020-05-10");
    type(box, /^Purchase price \(\$\)/, "100000");
    fireEvent.click(within(box).getByRole("combobox", { name: "Metropolitan area" }));
    fireEvent.click(await screen.findByText("Abilene, TX"));
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent[0]?.body).toMatchObject({ country: "US", index_series: "fhfa:10180" });
    });
  });

  it("corrects a property, sending its start only when it changed", async () => {
    serve([FLAT], [FLAT_FIGURES], { change: ["rows_before"] });
    renderWithProviders(<RealEstatePage />);
    const open = async () => {
      fireEvent.click(await screen.findByRole("button", { name: "Edit the details of The flat" }));
      return screen.findByRole("dialog", { name: "Edit property" });
    };
    let box = await open();
    expect(within(box).getByLabelText(/^Country/)).toBeDisabled();
    type(box, /^Purchase date/, "2022-06-01");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    expect(await within(box).findByRole("alert")).toHaveTextContent("recorded from before");
    expect(sent[0]?.body).toMatchObject({ first_value: { date: "2022-06-01", month_only: true } });
    fireEvent.click(within(box).getByRole("button", { name: "Cancel" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });

    box = await open();
    type(box, /^Name/, "Renamed");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent).toHaveLength(2);
    });
    expect(sent[1]).toEqual({
      method: "PATCH",
      path: "/api/properties/5",
      body: {
        name: "Renamed",
        occupancy: "rented",
        city: "Haifa",
        street: "Example 1",
        area_sqm: "64",
        has_mortgage: false,
        nadlan_link: null,
        land_parcel: null,
      },
    }); // the costs didn't change, so they aren't sent again
  });

  it("keeps the block, the parcel and the sub-parcel, checked as whole numbers", async () => {
    serve([{ ...FLAT, land_parcel: "10001-20-3" }], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: "Edit the details of The flat" }));
    const box = await screen.findByRole("dialog", { name: "Edit property" });
    const save = () => {
      fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    };
    expect(within(box).getByLabelText(/^Block \(/)).toHaveValue("10001");
    expect(within(box).getByLabelText(/^Parcel/)).toHaveValue("20");
    expect(within(box).getByLabelText(/^Sub-parcel/)).toHaveValue("3");
    // The parcel is needed with a block, and each is a whole number above zero.
    type(box, /^Parcel/, "");
    type(box, /^Sub-parcel/, "0");
    save();
    expect(within(box).getAllByText("Enter a whole number.")).toHaveLength(2);
    expect(sent).toEqual([]);
    type(box, /^Parcel/, "0021");
    type(box, /^Sub-parcel/, " ");
    save();
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toMatchObject({ land_parcel: "10001-0021" });
  });

  it("asks for the purchase afresh when the property started from a known value", async () => {
    const known: Property = {
      ...FLAT,
      values: [
        {
          id: 2,
          date: "2020-01-01",
          month_only: true,
          amount: "1100000",
          kind: "known_value",
          ...TYPED,
        },
      ],
    };
    serve([known], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    fireEvent.click(within(card).getByRole("button", { name: /^The purchase date and price/ }));
    const box = await screen.findByRole("dialog");
    fireEvent.click(within(box).getByRole("radio", { name: /When I bought it/ }));
    expect(within(box).getByLabelText(/^Purchase date/)).toHaveValue("");
    expect(within(box).getByLabelText(/^Purchase price/)).toHaveValue("");
    fireEvent.click(within(box).getByRole("radio", { name: /What it was worth/ }));
    expect(within(box).getByLabelText(/^What it was worth \(/)).toHaveValue("1100000");
    fireEvent.click(within(box).getByRole("radio", { name: /When I bought it/ }));
    type(box, /^Purchase date/, "2015-03-01");
    type(box, /^Purchase price/, "900000");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent[0]?.body).toMatchObject({
        first_value: { date: "2015-03-01", month_only: false, amount: "900000", kind: "purchase" },
      });
    });
  });

  it("leaves costs that a file lists to the file", async () => {
    serve([FLAT], [{ ...FLAT_FIGURES, costs_in_rows: true }]);
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: /Edit the details/ }));
    const box = await screen.findByRole("dialog");
    expect(box).toHaveTextContent("A file you added lists these costs (₪30,000)");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).not.toHaveProperty("costs");
  });

  it("saves three costs with dates and kinds in the order typed, and drops a removed or blank one", async () => {
    serve([FLAT], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: /Edit the details/ }));
    const box = await screen.findByRole("dialog");
    // The stored cost shows as one line, its missing date empty.
    expect(within(box).getByLabelText("Amount of cost 1")).toHaveValue("30000");
    expect(within(box).getByLabelText("Date of cost 1")).toHaveValue("");
    expect(within(box).queryByRole("button", { name: /^Remove cost/ })).not.toBeInTheDocument();
    type(box, /^Kind of cost 1/, "purchase_tax");
    fireEvent.click(within(box).getByRole("button", { name: "Add another cost" }));
    type(box, /^Amount of cost 2/, "5000");
    type(box, /^Date of cost 2/, "2022-04-01");
    type(box, /^Kind of cost 2/, "lawyer");
    fireEvent.click(within(box).getByRole("button", { name: "Add another cost" }));
    fireEvent.click(within(box).getByRole("button", { name: "Add another cost" }));
    type(box, /^Amount of cost 3/, "999");
    fireEvent.click(within(box).getByRole("button", { name: "Remove cost 3" }));
    // The blank line (now 3) is dropped; the fourth added line gets filled and kept.
    type(box, /^Amount of cost 3/, "700");
    type(box, /^Kind of cost 3/, "index_linkage");
    fireEvent.click(within(box).getByRole("button", { name: "Add another cost" }));
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toMatchObject({
      costs: [
        { amount: "30000", date: null, kind: "purchase_tax" },
        { amount: "5000", date: "2022-04-01", kind: "lawyer" },
        { amount: "700", date: null, kind: "index_linkage" },
      ],
    });
  });

  it("shows the stored costs one line each, and sends none when all are removed", async () => {
    const many: Property = {
      ...FLAT,
      costs: [
        { id: 1, amount: "100", date: "2022-03-05", kind: "agent" },
        { id: 2, amount: "200", date: null, kind: null },
      ],
    };
    serve([many], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: /Edit the details/ }));
    const box = await screen.findByRole("dialog");
    expect(within(box).getByLabelText("Amount of cost 1")).toHaveValue("100");
    expect(within(box).getByLabelText("Date of cost 1")).toHaveValue("2022-03-05");
    expect(within(box).getByLabelText("Kind of cost 1")).toHaveValue("agent");
    expect(within(box).getByLabelText("Amount of cost 2")).toHaveValue("200");
    fireEvent.click(within(box).getByRole("button", { name: "Remove cost 2" }));
    type(box, /^Amount of cost 1/, "");
    type(box, /^Date of cost 1/, "");
    type(box, /^Kind of cost 1/, "");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toMatchObject({ costs: [] });
  });

  it("refuses a cost with no amount, a bad one, or a future one", async () => {
    serve([FLAT], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: /Edit the details/ }));
    const box = await screen.findByRole("dialog");
    type(box, /^Amount of cost 1/, "");
    type(box, /^Kind of cost 1/, "lawyer");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    expect(within(box).getByText(/Enter a positive amount/)).toBeInTheDocument();
    type(box, /^Amount of cost 1/, "-5");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    expect(within(box).getByText(/Enter a positive amount/)).toBeInTheDocument();
    type(box, /^Amount of cost 1/, "50");
    type(box, /^Date of cost 1/, "2999-01-01");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    expect(within(box).getByText(/Enter a date/)).toBeInTheDocument();
    expect(sent).toEqual([]);
  });

  it("words the server's costs errors", async () => {
    serve([FLAT], [FLAT_FIGURES], { change: ["bad_costs"] });
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: /Edit the details/ }));
    const box = await screen.findByRole("dialog");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    expect(await within(box).findByRole("alert")).toHaveTextContent(
      "The costs of buying must be a positive amount",
    );
  });

  it("says how many recorded rows go with a property, and deletes just those", async () => {
    serve([{ ...FLAT, rows: 12 }], [FLAT_FIGURES], { change: ["has_rows"] });
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: /Edit the details/ }));
    const box = await screen.findByRole("dialog");
    fireEvent.click(within(box).getByRole("button", { name: "Delete this property" }));
    fireEvent.click(within(box).getByRole("button", { name: "Keep" }));
    fireEvent.click(within(box).getByRole("button", { name: "Delete this property" }));
    expect(box).toHaveTextContent(
      "its values and the 12 rows (rent, costs, mortgage) recorded on it",
    );
    expect(sent).toEqual([]);
    fireEvent.click(within(box).getByRole("button", { name: "Delete" }));
    expect(await within(box).findByRole("alert")).toHaveTextContent("nothing was deleted");
    expect(sent).toEqual([{ method: "DELETE", path: "/api/properties/5?rows=12", body: null }]);
  });

  it("deletes a property with no rows after asking", async () => {
    serve([FLAT], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: /Edit the details/ }));
    const box = await screen.findByRole("dialog");
    fireEvent.click(within(box).getByRole("button", { name: "Delete this property" }));
    expect(box).toHaveTextContent("Delete The flat and its values?");
    fireEvent.click(within(box).getByRole("button", { name: "Delete" }));
    await waitFor(() => {
      expect(sent).toEqual([{ method: "DELETE", path: "/api/properties/5?rows=0", body: null }]);
    });
  });
});

describe("a property's values", () => {
  it("adds one, and corrects or deletes one entered before", async () => {
    serve([FLAT], [FLAT_FIGURES], { change: ["value_exists"] });
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: "Enter a value for The flat" }));
    const box = await screen.findByRole("dialog", { name: "Values of The flat" });
    const [, start = box] = within(box).getAllByRole("listitem");
    expect(start).toHaveTextContent("Purchase price, 03/2022 · Corrected in the property's");
    expect(within(start).queryByRole("button")).toBeNull(); // the start is the form's

    fireEvent.click(within(box).getByRole("button", { name: "Add value" }));
    expect(within(box).getByText(/Enter a positive amount/)).toBeInTheDocument();
    type(box, /^Date/, "2025-01-05");
    type(box, /^Value/, "1050000");
    fireEvent.click(within(box).getByRole("button", { name: "Add value" }));
    expect(await within(box).findByRole("alert")).toHaveTextContent("already a value of this kind");
    expect(sent[0]).toMatchObject({
      method: "POST",
      path: "/api/properties/5/values",
      body: { date: "2025-01-05", month_only: false, amount: "1050000", kind: "appraisal" },
    });

    fireEvent.click(within(box).getByRole("button", { name: "Edit the value of 20/05/2026" }));
    type(box, /^Where it is from/, "tax_assessment");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent[1]).toMatchObject({
        method: "PUT",
        path: "/api/properties/5/values/2",
        body: { date: "2026-05-20", amount: "1100000", kind: "tax_assessment" },
      });
    });
    await within(box).findByRole("button", { name: "Add value" });
    fireEvent.click(within(box).getByRole("button", { name: "Edit the value of 20/05/2026" }));
    fireEvent.click(within(box).getByRole("button", { name: "Cancel" }));
    fireEvent.click(within(box).getByRole("button", { name: "Delete the value of 20/05/2026" }));
    fireEvent.click(within(box).getByRole("button", { name: "Delete" }));
    await waitFor(() => {
      expect(sent[2]).toMatchObject({ method: "DELETE", path: "/api/properties/5/values/2" });
    });
  });
});

describe("where a property is", () => {
  const at = (check: Property["location"]["check"], over: Partial<Property> = {}): Property => ({
    ...FLAT,
    location: {
      check,
      matched: check === "suggested" || check === "confirmed" ? "Sample Street 1, Haifa" : null,
      latitude: check === "confirmed" ? 32.5 : null,
      longitude: check === "confirmed" ? 35.25 : null,
      street_unlisted: false,
      similar_streets: [],
    },
    ...over,
  });

  it("shows a checked address on a credited map", async () => {
    serve([at("confirmed")], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    const map = await screen.findByRole("region", { name: "Map of The flat" });
    // The map is left to right: the credit has its own direction, or a Hebrew one is out of order.
    const credit = within(map).getByRole("link", { name: "OpenStreetMap" }).closest("bdi");
    expect(credit).toHaveAttribute("dir", "auto");
    expect(credit).toHaveTextContent("© OpenStreetMap contributors");
    expect(within(map).getByRole("button", { name: "Zoom in" })).toBeInTheDocument();
    const tile = map.querySelector("img");
    expect(tile?.src).toMatch(/^https:\/\/tile\.openstreetmap\.org\/16\//);
    expect(tile?.referrerPolicy).toBe("strict-origin-when-cross-origin");
    expect(screen.getByText(/On the map:/)).toHaveTextContent("On the map: Sample Street 1, Haifa");
  });

  it("asks whether the address found is the one", async () => {
    serve([at("suggested")], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    expect(await screen.findByText(/Did you mean/)).toHaveTextContent(
      "Did you mean Sample Street 1, Haifa?",
    );
    fireEvent.click(screen.getByRole("button", { name: "Yes, that's it" }));
    await waitFor(() => {
      expect(sent).toEqual([
        {
          method: "PUT",
          path: "/api/properties/5/address",
          body: { matched: "Sample Street 1, Haifa", correct: true },
        },
      ]);
    });
  });

  it.each([
    [null, "This address isn't checked", "Check the address"],
    ["failed", "the lookup didn't work", "Try again"],
  ] as const)("has an address looked up (%s)", async (state, text, action) => {
    serve([at(state)], [FLAT_FIGURES], { change: ["address_incomplete"] });
    renderWithProviders(<RealEstatePage />);
    expect(await screen.findByText(new RegExp(text))).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: action }));
    expect(await screen.findByRole("alert")).toHaveTextContent("needs a street and a city");
    expect(sent[0]).toMatchObject({ method: "POST", path: "/api/properties/5/address" });
  });

  it.each([
    ["not_found", {}, "no match was found", "Correct the address"],
    [null, { street: null }, "needs a street and a city", "Add the address"],
  ] as const)(
    "opens the form for an address to correct (%s)",
    async (state, over, text, action) => {
      serve([at(state, over)], [FLAT_FIGURES]);
      renderWithProviders(<RealEstatePage />);
      expect(await screen.findByText(new RegExp(text))).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: action }));
      expect(await screen.findByRole("dialog", { name: "Edit property" })).toBeInTheDocument();
    },
  );

  const unlisted = (similar: string[]): Property => {
    const home = at("not_found");
    return {
      ...home,
      location: { ...home.location, street_unlisted: true, similar_streets: similar },
    };
  };

  it("offers the listed streets that may have been meant, and saves the one chosen", async () => {
    serve([unlisted(["הרצל 5", "הרצליה 5"])], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    const offered = await screen.findByRole("group", { name: "Did you mean:" });
    expect(screen.getByText(/isn't in the town's official street list/)).toBeInTheDocument();
    expect(within(offered).getAllByRole("button")).toHaveLength(2);
    fireEvent.click(within(offered).getByRole("button", { name: "הרצל 5" }));
    await waitFor(() => {
      expect(sent).toEqual([
        { method: "PATCH", path: "/api/properties/5", body: { street: "הרצל 5" } },
      ]);
    });
  });

  it.each([
    ["manage", []],
    ["view", ["הרצל 5"]],
  ] as const)("only says that a street isn't listed (%s)", async (role, similar) => {
    serve([unlisted([...similar])], [FLAT_FIGURES], { role });
    renderWithProviders(<RealEstatePage />);
    expect(await screen.findByText(/isn't in the town's official street list/)).toBeInTheDocument();
    expect(screen.queryByText("Did you mean:")).toBeNull();
  });

  it("says that a lookup is under way, and offers a viewer nothing", async () => {
    serve([at("waiting"), at("suggested", { account_id: 6 })], [FLAT_FIGURES], { role: "view" });
    renderWithProviders(<RealEstatePage />);
    expect(await screen.findByText("Looking up the address...")).toBeInTheDocument();
    expect(screen.getByText(/This address isn't checked/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Check|Yes/ })).toBeNull();
  });
});

it("reads an amount as typed, and nothing else", () => {
  expect(amountOf(" ₪1,250,000.50 ")).toBe("1250000.50");
  for (const bad of ["", "0", "0.00", "-5", "1.234", "1e6", "abc"])
    expect(amountOf(bad)).toBe(null);
});

describe("a price paid in several payments", () => {
  const PAID = [
    { id: 1, date: "2022-03-01", amount: "300000", paid_by: "owner" as const },
    { id: 2, date: "2022-06-01", amount: "200000", paid_by: "mortgage" as const },
  ];
  const withPayments: Property = { ...FLAT, payments: PAID, to_pay: "400000" };

  async function openForm(property: Property) {
    serve([property], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: /Edit the details/ }));
    return screen.findByRole("dialog");
  }

  it("offers the list only once asked, and sends no payments for a price paid at once", async () => {
    const box = await openForm(FLAT);
    expect(within(box).queryByLabelText("Date of payment 1")).not.toBeInTheDocument();
    fireEvent.click(within(box).getByRole("checkbox", { name: /Paid in several payments/ }));
    expect(within(box).getByLabelText("Date of payment 1")).toHaveValue("");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).not.toHaveProperty("payments");
  });

  it("shows how much of the price is still to pay as payments are typed", async () => {
    const box = await openForm(FLAT);
    fireEvent.click(within(box).getByRole("checkbox", { name: /Paid in several payments/ }));
    type(box, /^Date of payment 1/, "2022-03-01");
    type(box, /^Amount of payment 1/, "300,000");
    expect(within(box).getByRole("status")).toHaveTextContent("Still to pay the seller: ₪600,000");
    fireEvent.click(within(box).getByRole("button", { name: "Add another payment" }));
    type(box, /^Date of payment 2/, "2022-06-01");
    type(box, /^Amount of payment 2/, "200,000");
    type(box, /^Who paid payment 2/, "mortgage");
    expect(within(box).getByRole("status")).toHaveTextContent("₪400,000");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toMatchObject({
      payments: [
        { date: "2022-03-01", amount: "300000", paid_by: "owner" },
        { date: "2022-06-01", amount: "200000", paid_by: "mortgage" },
      ],
    });
  });

  it("says before sending that payments above the price are not the price", async () => {
    const box = await openForm(FLAT);
    fireEvent.click(within(box).getByRole("checkbox", { name: /Paid in several payments/ }));
    type(box, /^Date of payment 1/, "2022-03-01");
    type(box, /^Amount of payment 1/, "950000");
    const alert = within(box).getByRole("alert");
    expect(alert).toHaveTextContent("more than the price of ₪900,000");
    expect(alert).toHaveTextContent("Index linkage paid on top of the contract price is a cost");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    expect(sent).toEqual([]);
  });

  it("takes a cost from before the purchase, and asks once when it is long before", async () => {
    const box = await openForm(FLAT);
    const save = (name: string) => {
      fireEvent.click(within(box).getByRole("button", { name }));
    };
    type(box, /^Amount of cost 1/, "50");
    type(box, /^Date of cost 1/, "2001-01-01");
    save("Save");
    expect(within(box).getByRole("alert")).toHaveTextContent(
      "more than a year before the purchase: 01/01/2001",
    );
    expect(sent).toEqual([]);
    // Another day is asked about anew.
    type(box, /^Date of cost 1/, "2001-01-02");
    expect(within(box).queryByRole("alert")).toBeNull();
    save("Save");
    save("Save anyway");
    await waitFor(() => {
      expect(sent[0]?.body).toMatchObject({ costs: [{ amount: "50", date: "2001-01-02" }] });
    });
  });

  describe("a purchase day moved past what a file says was paid", () => {
    const paidInFile = {
      ...FLAT,
      payments_in_rows: true,
      paid_days_in_rows: ["2022-02-01", "2022-03-01", "2023-06-01"],
    };
    const save = (box: HTMLElement, name: string) => {
      fireEvent.click(within(box).getByRole("button", { name }));
    };

    it("asks once when it leaves some more than a year before it", async () => {
      const box = await openForm(paidInFile);
      type(box, /^Purchase date/, "2024-03-01");
      save(box, "Save");
      expect(within(box).getByRole("alert")).toHaveTextContent(
        /more than a year before this purchase date, the earliest on 01\/02\/2022/,
      );
      expect(sent).toEqual([]);
      // Another day is asked about anew.
      type(box, /^Purchase date/, "2025-03-01");
      expect(within(box).queryByRole("alert")).toBeNull();
      save(box, "Save");
      save(box, "Save anyway");
      await waitFor(() => {
        expect(sent[0]?.body).toMatchObject({ first_value: { date: "2025-03-01" } });
      });
    });

    it("asks about them together with a typed cost", async () => {
      const box = await openForm(paidInFile);
      type(box, /^Purchase date/, "2024-03-01");
      type(box, /^Date of cost 1/, "2001-01-01");
      save(box, "Save");
      const [file, typed] = within(box).getAllByRole("alert");
      expect(file).toHaveTextContent("01/02/2022");
      expect(typed).toHaveTextContent("before the purchase: 01/01/2001");
      save(box, "Save anyway");
      await waitFor(() => {
        expect(sent).toHaveLength(1);
      });
    });

    it("asks when a known value becomes a purchase on its own day", async () => {
      const known = { ...TYPED, id: 1, month_only: false, amount: "900000" };
      const box = await openForm({
        ...paidInFile,
        values: [{ ...known, date: "2024-03-01", kind: "known_value" }],
      });
      fireEvent.click(within(box).getByRole("radio", { name: /bought/i }));
      type(box, /^Purchase date/, "2024-03-01");
      type(box, /^Purchase price/, "900000");
      save(box, "Save");
      expect(within(box).getByRole("alert")).toHaveTextContent("01/02/2022");
      expect(sent).toEqual([]);
    });

    it.each([
      ["within a year of them", paidInFile, "2023-02-01"],
      [
        "where it was, saved before",
        { ...paidInFile, paid_days_in_rows: ["2001-01-01"] },
        "2022-03-01",
      ],
    ])("asks nothing with the day %s", async (_, property, day) => {
      const box = await openForm(property);
      type(box, /^Purchase date/, day);
      save(box, "Save");
      await waitFor(() => {
        expect(sent).toHaveLength(1);
      });
    });
  });

  it("asks nothing of a payment from shortly before the purchase", async () => {
    const box = await openForm(FLAT);
    fireEvent.click(within(box).getByRole("checkbox", { name: /Paid in several payments/ }));
    type(box, /^Amount of payment 1/, "100");
    const bought = startOf(FLAT)?.date ?? "";
    type(box, /^Date of payment 1/, `${String(Number(bought.slice(0, 4)) - 1)}-12-31`);
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
  });

  it("asks for the date of a payment", async () => {
    const box = await openForm(FLAT);
    fireEvent.click(within(box).getByRole("checkbox", { name: /Paid in several payments/ }));
    type(box, /^Amount of payment 1/, "100");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    expect(within(box).getByText(/Enter a date/)).toBeInTheDocument();
    expect(sent).toEqual([]);
  });

  it("loads the stored payments and sends them only when changed", async () => {
    const box = await openForm(withPayments);
    expect(within(box).getByRole("checkbox", { name: /Paid in several payments/ })).toBeChecked();
    expect(within(box).getByLabelText("Amount of payment 1")).toHaveValue("300000");
    expect(within(box).getByLabelText("Date of payment 2")).toHaveValue("2022-06-01");
    expect(within(box).getByLabelText("Who paid payment 2")).toHaveValue("mortgage");
    expect(within(box).getByRole("status")).toHaveTextContent("Still to pay the seller: ₪400,000");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).not.toHaveProperty("payments");
  });

  it("leaves payments that a file lists to the file", async () => {
    const box = await openForm({ ...withPayments, payments_in_rows: true });
    expect(box).toHaveTextContent("A file you added lists the payments of the price");
    expect(within(box).queryByRole("checkbox", { name: /Paid in several payments/ })).toBeNull();
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).not.toHaveProperty("payments");
  });

  describe("typed payments a file replaced that refuse a lower price", () => {
    /** `opened`: the payments the form opens with, when others were typed elsewhere since. */
    async function refused(opened = PAID) {
      const served = [{ ...withPayments, payments: opened, payments_in_rows: true }];
      serve(served, [FLAT_FIGURES], { change: ["typed_payments_above_price"] });
      renderWithProviders(<RealEstatePage />);
      fireEvent.click(await screen.findByRole("button", { name: /Edit the details/ }));
      const box = await screen.findByRole("dialog");
      type(box, /^Purchase price/, "450000");
      served[0] = { ...withPayments, payments_in_rows: true };
      expect(within(box).queryByLabelText("Amount of payment 1")).toBeNull();
      fireEvent.click(within(box).getByRole("button", { name: "Save" }));
      expect(await within(box).findByLabelText("Amount of payment 1")).toHaveValue("300000");
      expect(sent[0]?.body).not.toHaveProperty("payments");
      expect(box).toHaveTextContent("The payments you typed before adding the file come to more");
      expect(box).toHaveTextContent("They count again if the file is removed");
      expect(box).toHaveTextContent("The payments come to ₪500,000, more than the price");
      return box;
    }

    it("are shown, and corrected with the price", async () => {
      const box = await refused();
      fireEvent.click(within(box).getByRole("button", { name: "Save" }));
      expect(sent).toHaveLength(1); // still above it
      type(box, /^Amount of payment 1/, "250000");
      expect(within(box).queryByRole("status")).toBeNull(); // the file says what is to pay
      fireEvent.click(within(box).getByRole("button", { name: "Save" }));
      await waitFor(() => {
        expect(sent).toHaveLength(2);
      });
      expect(sent[1]?.body).toMatchObject({
        first_value: { amount: "450000" },
        payments: [
          { date: "2022-03-01", amount: "250000", paid_by: "owner" },
          { date: "2022-06-01", amount: "200000", paid_by: "mortgage" },
        ],
      });
    });

    it.each([[[]], [PAID.map((p) => ({ ...p, amount: "1" }))]])(
      "are shown as they are now, not as when the form opened",
      async (opened) => {
        const box = await refused(opened);
        expect(
          within(box).getByRole("checkbox", { name: /Paid in several payments/ }),
        ).toBeChecked();
        expect(within(box).getByLabelText("Amount of payment 2")).toHaveValue("200000");
        fireEvent.click(within(box).getByRole("button", { name: "Save" }));
        expect(sent).toHaveLength(1); // nothing is replaced by the older list
      },
    );

    it("don't hold the purchase day back while they stay as they are", async () => {
      const box = await refused();
      type(box, /^Purchase price/, "900000");
      type(box, /^Purchase date/, "2022-04-01");
      fireEvent.click(within(box).getByRole("button", { name: "Save" }));
      await waitFor(() => {
        expect(sent).toHaveLength(2);
      });
      expect(sent[1]?.body).toMatchObject({ first_value: { date: "2022-04-01" } });
      expect(sent[1]?.body).not.toHaveProperty("payments");
    });

    it("are shown, and removed with the box", async () => {
      const box = await refused();
      fireEvent.click(within(box).getByRole("checkbox", { name: /Paid in several payments/ }));
      fireEvent.click(within(box).getByRole("button", { name: "Save" }));
      await waitFor(() => {
        expect(sent).toHaveLength(2);
      });
      expect(sent[1]?.body).toMatchObject({ first_value: { amount: "450000" }, payments: [] });
    });
  });

  it("sends [] when the payments are taken away", async () => {
    const box = await openForm(withPayments);
    fireEvent.click(within(box).getByRole("checkbox", { name: /Paid in several payments/ }));
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]?.body).toMatchObject({ payments: [] });
  });

  it("words the server's payment errors", async () => {
    serve([FLAT], [FLAT_FIGURES], { change: ["payments_above_price"] });
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: /Edit the details/ }));
    const box = await screen.findByRole("dialog");
    fireEvent.click(within(box).getByRole("button", { name: "Save" }));
    expect(await within(box).findByRole("alert")).toHaveTextContent(
      "The payments come to more than the price",
    );
  });

  it("names what is still to pay the seller apart from the mortgage", async () => {
    const owing: Property = {
      ...mortgaged({ owed: "700000", owed_to_seller: "200000", equity: "420000" }),
      payments: PAID,
      to_pay: "200000",
    };
    serve([owing], [{ ...MORTGAGED_FIGURES, to_seller_ils: "200000" }], {
      owed: "700000",
      equity: "420000",
    });
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(card).toHaveTextContent("Mortgage left₪500,000");
    expect(card).toHaveTextContent("Still to pay the seller of the price: ₪200,000");
    expect(tiles()[1]).toContain("Owed on mortgages and to sellers₪700,000");
  });

  it("shows a seller's debt with no mortgage statement as a debt of its own", async () => {
    const owing: Property = {
      ...FLAT,
      estimate: FLAT.estimate && {
        ...FLAT.estimate,
        owed: "200000",
        owed_to_seller: "200000",
        equity: "920000",
      },
    };
    serve([owing], [FLAT_FIGURES], { owed: "200000", equity: "920000" });
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(card).toHaveTextContent("Still to pay the seller of the price: ₪200,000");
    expect(card).not.toHaveTextContent("Mortgage left");
  });

  it("asks to check the payments marked as the mortgage's against its statement", async () => {
    const off: Property = {
      ...mortgaged({
        owed: "300000",
        owed_to_seller: "0",
        loan_gap: "-50000",
        loan_lent: "150000",
      }),
      payments: PAID,
    };
    serve([off], [MORTGAGED_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(card).toHaveTextContent(
      "The bank's statement says the mortgage lent ₪150,000 for the purchase, but the payments " +
        "marked as paid by the mortgage come to ₪200,000. Check those payments against the statement.",
    );
    expect(card).toHaveTextContent("₪50,000 between them counts as money you paid");
  });

  it("says nothing of a gap when there is none", async () => {
    serve([{ ...withPayments }], [FLAT_FIGURES]);
    renderWithProviders(<RealEstatePage />);
    const card = await screen.findByRole("region", { name: "The flat" });
    expect(card).not.toHaveTextContent("Check those payments");
  });
});

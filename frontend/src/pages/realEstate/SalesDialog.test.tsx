import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { FLAT, portfolioRoutes, renderWithProviders, TYPED } from "../../testing/fakeApi";
import type { Comparison, Property } from "./realEstateApi";
import { RealEstatePage } from "./RealEstatePage";

const FOUND: Comparison = {
  day: "2026-11-15",
  basis: "district_index",
  index_day: "2026-08-31",
  sales: [
    { whole: "1000000", price: "1010000", per_sqm: "16000" },
    { whole: "1100000", price: "1110000", per_sqm: "17000" },
    { whole: "1200000", price: "1210000", per_sqm: "18000" },
  ],
  checks: [],
  amount: "1088000.00",
  low: "1056000.00",
  high: "1120000.00",
  enough: 3,
};
const URL_OF_DEALS = "https://www.nadlan.gov.il/?view=address&id=123&page=deals";
const LINKED: Property = { ...FLAT, nadlan_url: URL_OF_DEALS };

const sent: { path: string; body: unknown }[] = [];

/** Answers the preview with each of `found` in turn (a string: an error's code), then the last. */
function serve(property: Property, found: (Comparison | string)[], saving?: string) {
  sent.length = 0;
  const answers = [...found];
  const routes = portfolioRoutes({ "/api/properties": [property] });
  const json = (body: unknown, status: number) =>
    new Response(JSON.stringify(body), {
      status,
      headers: { "Content-Type": "application/json" },
    });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const { pathname: path } = new URL(request.url);
      if (request.method === "GET") return json(routes[path], 200);
      sent.push({ path, body: await request.json() });
      const answer = path.endsWith("/preview")
        ? answers.length > 1
          ? answers.shift()
          : answers[0]
        : (saving ?? property);
      return typeof answer === "string"
        ? json({ code: answer, message: "x", details: {} }, 409)
        : json(answer, 200);
    }),
  );
}

const sale = (n: number) => within(screen.getByRole("group", { name: `Sale ${String(n)}` }));

function type(n: number, label: RegExp, value: string) {
  fireEvent.change(sale(n).getByLabelText(label), { target: { value } });
}

function enter(n: number, date: string, sqm: string, price: string) {
  type(n, /Date of sale/, date);
  type(n, /Size/, sqm);
  type(n, /Price/, price);
}

async function open() {
  renderWithProviders(<RealEstatePage />);
  fireEvent.click(await screen.findByRole("button", { name: "Enter a value for The flat" }));
  fireEvent.click(screen.getByRole("button", { name: "Estimate from similar homes sold" }));
}

const calculate = () => {
  fireEvent.click(screen.getByRole("button", { name: "Calculate the estimate" }));
};

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
});

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

describe("similar homes sold", () => {
  it("shows the estimate of the sales entered, then saves it as shown", async () => {
    serve(LINKED, [FOUND]);
    await open();
    expect(
      within(screen.getByRole("dialog")).getByRole("link", { name: /nadlan\.gov\.il/ }),
    ).toHaveAttribute("href", URL_OF_DEALS);
    enter(1, "2026-05-01", "62.5", "1,000,000");
    enter(2, "2026-06-01", "65", "550000");
    type(2, /Share sold/, ".5");
    type(2, /Rooms/, "3.5");
    type(2, /Floor/, "-1");
    enter(3, "2026-07-01", "66", "1200000");
    calculate();
    expect(await screen.findByText("₪1,088,000")).toBeInTheDocument();
    expect(screen.getByText(/between ₪1,056,000 and ₪1,120,000/)).toBeInTheDocument();
    expect(screen.getByText("Sale 2: ₪17,000 per m²")).toBeInTheDocument();
    expect(screen.getByText(/house-price index brought each price/)).toBeInTheDocument();
    const rest = { share: "1", rooms: null, floor: null, note: null };
    const sales = [
      { ...rest, date: "2026-05-01", area_sqm: "62.5", price: "1000000" },
      {
        ...{ date: "2026-06-01", area_sqm: "65", price: "550000", share: "0.5" },
        ...{ rooms: "3.5", floor: -1, note: null },
      },
      { ...rest, date: "2026-07-01", area_sqm: "66", price: "1200000" },
    ];
    expect(sent).toEqual([
      { path: "/api/properties/5/sales/preview", body: { sales, value_id: null } },
    ]);
    fireEvent.click(screen.getByRole("button", { name: "Save this estimate" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(sent[1]).toEqual({
      path: "/api/properties/5/sales",
      body: { sales, value_id: null, amount: "1088000.00", agreed: [] },
    });
  });

  it("asks about each doubt and saves only once all are answered", async () => {
    const checks: Comparison["checks"] = [
      { key: "same_sale:1", code: "same_sale", sale: 1, other: 0, asks: true },
      { key: "far_below:2", code: "far_below", sale: 2, other: null, asks: true },
      { key: "part:2", code: "part", sale: 2, other: null, asks: false },
    ];
    serve(FLAT, [{ ...FOUND, checks }]);
    await open();
    fireEvent.click(screen.getByRole("button", { name: "Add a sale" }));
    enter(1, "2026-05-01", "60", "1000000");
    enter(3, "2026-05-01", "60", "1000000"); // the second stays empty: the numbers are the form's
    enter(4, "2026-07-01", "60", "500000");
    calculate();
    const save = await screen.findByRole("button", { name: "Save this estimate" });
    expect(save).toBeDisabled();
    expect(screen.getByText(/brought to the whole home: ₪1,200,000/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: /Sale 3 has the same .* as sale 1/ }));
    expect(save).toBeDisabled();
    const low = screen.getByRole("checkbox", { name: /Sale 4 comes to ₪18,000 per m², far below/ });
    fireEvent.click(low);
    expect(save).toBeEnabled();
    fireEvent.click(low);
    expect(save).toBeDisabled();
    fireEvent.click(low);
    fireEvent.click(save);
    await waitFor(() => {
      expect(sent[1]?.body).toMatchObject({ agreed: ["same_sale:1", "far_below:2"] });
    });
  });

  it("forgets the estimate when a sale changes", async () => {
    serve(FLAT, [FOUND]);
    await open();
    enter(1, "2026-05-01", "60", "1000000");
    calculate();
    await screen.findByText("₪1,088,000");
    type(1, /Price/, "1100000");
    expect(screen.queryByText("₪1,088,000")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save this estimate" })).not.toBeInTheDocument();
  });

  it("says what is missing in a sale, and sends nothing", async () => {
    serve(FLAT, [FOUND]);
    await open();
    calculate();
    expect(screen.getByText("Enter the sales first.")).toBeInTheDocument();
    type(1, /Share sold/, "2");
    type(1, /Rooms/, "x");
    type(1, /Floor/, "1.5");
    calculate();
    for (const said of [
      "Enter a date.",
      "Enter the size, with at most two decimals.",
      "Enter the price, with at most two decimals.",
      "Enter a number up to 1, such as 0.5.",
      "Enter a number, such as 3.5.",
      "Enter a whole number.",
    ])
      expect(sale(1).getByText(said)).toBeInTheDocument();
    expect(sent).toEqual([]);
    fireEvent.click(screen.getByRole("button", { name: "Remove sale 1" }));
    expect(screen.queryByRole("group", { name: "Sale 3" })).not.toBeInTheDocument();
  });

  it("makes no estimate of too few sales, and says when no index brought the prices", async () => {
    const few = { ...FOUND, amount: null, low: null, high: null, index_day: null };
    serve(FLAT, [
      { ...few, basis: "flat" },
      { ...few, basis: "awaiting_index" },
    ]);
    await open();
    enter(1, "2026-05-01", "60", "1000000");
    calculate();
    expect(await screen.findByText(/needs at least 3 sales/)).toBeInTheDocument();
    expect(screen.getByText(/this property has no house-price index/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Save this estimate" })).not.toBeInTheDocument();
    calculate();
    expect(await screen.findByText(/comes with the next update/)).toBeInTheDocument();
  });

  it("says why an estimate wasn't made or saved", async () => {
    serve(FLAT, ["too_early", FOUND], "estimate_changed");
    await open();
    enter(1, "1980-05-01", "60", "1000000");
    calculate();
    expect(await screen.findByText(/too far back/)).toBeInTheDocument();
    calculate();
    fireEvent.click(await screen.findByRole("button", { name: "Save this estimate" }));
    expect(await screen.findByText(/has changed since it was shown/)).toBeInTheDocument();
  });

  it("corrects an earlier estimate from its own sales", async () => {
    const sales = [
      {
        ...{ date: "2026-01-01", area_sqm: "60", price: "500000", share: "0.5" },
        ...{ rooms: "3", floor: 2, note: "Two parts" },
      },
    ];
    const made = { low: "990000", high: "1010000", sales };
    const value = { id: 9, date: "2026-10-01", month_only: false, amount: "1000000" };
    const values = [...FLAT.values, { ...value, kind: "comparable_sales" as const, ...made }];
    serve({ ...FLAT, values }, [FOUND]);
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: "Enter a value for The flat" }));
    expect(screen.getByText(/From 1 sale\./)).toHaveTextContent("₪990,000");
    fireEvent.click(screen.getByRole("button", { name: "Edit the value of 01/10/2026" }));
    expect(sale(1).getByLabelText(/Share sold/)).toHaveValue("0.5");
    expect(sale(1).getByText("Two parts")).toBeInTheDocument();
    calculate();
    await screen.findByText("₪1,088,000");
    expect(sent[0]?.body).toEqual({ sales, value_id: 9 });
  });

  it("needs the property's own size, and offers its details", async () => {
    serve({ ...FLAT, area_sqm: null }, [FOUND]);
    await open();
    expect(screen.getByText(/Add the property's size in its details/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Calculate the estimate" })).toBeNull();
    fireEvent.click(screen.getAllByRole("button", { name: "Edit details" })[0] as HTMLElement);
    expect(screen.getByRole("dialog", { name: "Edit property" })).toBeInTheDocument();
  });

  it("links the card to the address's sales, and reminds after a year", async () => {
    const estimate = FLAT.estimate && { ...FLAT.estimate, checked_day: "2020-05-20" };
    serve({ ...LINKED, estimate }, [FOUND]);
    renderWithProviders(<RealEstatePage />);
    const link = await screen.findByRole("link", { name: /nadlan\.gov\.il/ });
    expect(link).toHaveAttribute("href", URL_OF_DEALS);
    fireEvent.click(screen.getByRole("button", { name: /Recent sales near it/ }));
    expect(
      screen.getByRole("dialog", { name: "Similar homes sold near The flat" }),
    ).toBeInTheDocument();
  });

  it("keeps the link pasted in the details", async () => {
    serve({ ...FLAT, values: FLAT.values.map((v) => ({ ...v, ...TYPED })) }, [FOUND], "bad_link");
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: "Edit the details of The flat" }));
    const field = screen.getByLabelText("Link to the address on nadlan.gov.il");
    fireEvent.change(field, { target: { value: ` ${URL_OF_DEALS} ` } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(await screen.findByText(/isn't a link to an address/)).toBeInTheDocument();
    expect(sent[0]?.body).toMatchObject({ nadlan_link: URL_OF_DEALS });
  });
});

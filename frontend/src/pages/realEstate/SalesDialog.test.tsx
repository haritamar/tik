import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { FLAT, portfolioRoutes, renderWithProviders, TYPED } from "../../testing/fakeApi";
import type { Comparison, Property, SalesFile } from "./realEstateApi";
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
const NONE = { low: null, high: null };
const TYPED_SALE = { parts: [], sale_value: null, land_parcel: null };
const URL_OF_DEALS = "https://www.nadlan.gov.il/?view=address&id=123&page=deals";
const LINKED: Property = { ...FLAT, nadlan_url: URL_OF_DEALS };

const files: string[] = [];
const sent: { path: string; body: unknown }[] = [];

const PART = { price: "400000", share: "0.5" };
/** Two sales from a file: one joined from two parts, one valued above its price. */
const READ: SalesFile = {
  sales: [
    {
      ...{ date: "2026-01-02", area_sqm: "80", price: "1000000", share: "1", rooms: "4" },
      ...{ floor: null, note: "1-2-3", sale_value: "1000000", land_parcel: "1-2-3" },
      parts: [PART, { price: "600000", share: "0.5" }],
    },
    {
      ...{ date: "2026-02-02", area_sqm: "100", price: "1300000", share: "1", rooms: null },
      ...{ floor: null, note: null, sale_value: "1400000", parts: [], land_parcel: "4-5" },
    },
  ],
  ...{ rows: 4, counted: true, joined: 1, left_out: 0, apart: [], cities: ["Haifa"] },
  ...{ street: null, property_type: null, suggested: 5 },
  kinds: [{ kind: "Flat", sales: 2 }],
  properties: [
    {
      ...{ account_id: 5, name: "The flat", city: "Haifa", street: "Example 1" },
      ...{ same_city: true, other_street: false },
    },
  ],
};

/** Answers the preview with each of `found` in turn (a string: an error's code), then the last. */
function serve(
  property: Property,
  found: (Comparison | string)[],
  saving?: string,
  file: SalesFile | { status: number; body: unknown } = READ,
) {
  sent.length = 0;
  files.length = 0;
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
      if (path.endsWith("/sales/file")) {
        files.push(((await request.formData()).get("file") as File).name);
        return "status" in file ? json(file.body, file.status) : json(file, 200);
      }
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

const sale = (n: number) =>
  within(screen.getByRole("group", { name: new RegExp(`^Sale ${String(n)}( ·|$)`) }));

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

const READ_BUTTON = "Read a file from the Tax Authority";

function choose() {
  expect(screen.getByRole("button", { name: READ_BUTTON })).toBeEnabled();
  fireEvent.change(screen.getByLabelText(READ_BUTTON, { selector: "input" }), {
    target: { files: [new File(["x"], "deals.xls")] },
  });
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
    const rest = { share: "1", rooms: null, floor: null, note: null, ...TYPED_SALE };
    const sales = [
      { ...rest, date: "2026-05-01", area_sqm: "62.5", price: "1000000" },
      {
        ...{ date: "2026-06-01", area_sqm: "65", price: "550000", share: "0.5" },
        ...{ rooms: "3.5", floor: -1, note: null, ...TYPED_SALE },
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
      { key: "same_sale:1", code: "same_sale", sale: 1, other: 0, asks: true, ...NONE },
      { key: "far_below:2", code: "far_below", sale: 2, other: null, asks: true, ...NONE },
      { key: "part:2", code: "part", sale: 2, other: null, asks: false, ...NONE },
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
        ...TYPED_SALE,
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

  it("fills the form from the Tax Authority's file, and asks about its sales", async () => {
    const checks: Comparison["checks"] = [
      {
        ...{ key: "uneven:1", code: "uneven", sale: 1, other: null, asks: true },
        ...{ low: "800000", high: "1200000" },
      },
      { key: "area:2", code: "area", sale: 2, other: null, asks: true, ...NONE },
      { key: "value:2", code: "value", sale: 2, other: null, asks: false, ...NONE },
    ];
    serve(FLAT, [{ ...FOUND, checks }]);
    await open();
    enter(1, "2026-05-01", "60", "1000000");
    choose();
    expect(await screen.findByText("2 sales in the file (rows in it: 4).")).toBeInTheDocument();
    expect(files).toEqual(["deals.xls"]);
    expect(screen.getByText(/One home was sold in parts/)).toBeInTheDocument();
    expect(screen.getByText("Flat (2)")).toBeInTheDocument();
    // After the one typed, in place of the empty ones.
    expect(sale(1).getByLabelText(/Price/)).toHaveValue("1000000");
    expect(sale(2).getByLabelText(/Rooms/)).toHaveValue("4");
    expect(sale(2).getByText("1-2-3")).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Sale 4" })).not.toBeInTheDocument();
    calculate();
    const uneven = await screen.findByRole("checkbox", {
      name: /sale 2 .* worth ₪800,000, and by another ₪1,200,000/,
    });
    expect(screen.getByText(/valued sale 3 at ₪1,400,000/)).toBeInTheDocument();
    const save = screen.getByRole("button", { name: "Save this estimate" });
    fireEvent.click(uneven);
    expect(save).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: /sale 3 is 100 m², and yours is 64 m²/ }));
    expect(save).toBeEnabled();
    expect((sent[0]?.body as { sales: unknown[] }).sales.slice(1)).toEqual(READ.sales);

    // Only the part sold at a market price: what the file said of the whole no longer holds.
    type(2, /Price/, "600000");
    type(2, /Share sold/, "0.5");
    type(3, /Rooms/, "3");
    calculate();
    await waitFor(() => {
      expect(sent).toHaveLength(2);
    });
    expect((sent[1]?.body as { sales: unknown[] }).sales.slice(1)).toEqual([
      { ...READ.sales[0], price: "600000", share: "0.5", parts: [], sale_value: null },
      { ...READ.sales[1], rooms: "3" },
    ]);
  });

  it("marks the sales in the same building and lists them first", async () => {
    const own = (land_parcel: string | null) => ({ ...FLAT, land_parcel });
    const [first, second] = READ.sales as [SalesFile["sales"][number], SalesFile["sales"][number]];
    const checks = [
      { key: "own_home:1", code: "own_home" as const, sale: 1, other: null, asks: true, ...NONE },
    ];
    // Another parcel of the block, one that can't be read, and the same parcel.
    serve(own("1-2-3"), [{ ...FOUND, checks }], undefined, {
      ...READ,
      sales: [{ ...second, land_parcel: "1-20-3" }, { ...second, land_parcel: null }, first],
    });
    await open();
    enter(1, "2026-05-01", "60", "1000000");
    choose();
    expect(await screen.findByText(/One sale is in the same building/)).toBeInTheDocument();
    expect(screen.getByText(/can't read the block and parcel of one sale/)).toBeInTheDocument();
    // After the one typed.
    expect(screen.getByRole("group", { name: "Sale 2 · Same building" })).toBeInTheDocument();
    expect(sale(2).getByText("1-2-3")).toBeInTheDocument();
    for (const name of ["Sale 1", "Sale 3", "Sale 4"])
      expect(screen.getByRole("group", { name })).toBeInTheDocument();
    calculate();
    const asked = await screen.findByRole("checkbox", { name: /Sale 2 has your property's own/ });
    const save = screen.getByRole("button", { name: "Save this estimate" });
    expect(save).toBeDisabled();
    fireEvent.click(asked);
    expect(save).toBeEnabled();
    const body = sent[0]?.body as { sales: { land_parcel: string | null }[] };
    expect(body.sales.map((s) => s.land_parcel)).toEqual([null, "1-2-3", "1-20-3", null]);
  });

  it("says when no sale is in the same building, or the property's parcel isn't known", async () => {
    serve({ ...FLAT, land_parcel: "9-9" }, [FOUND]);
    await open();
    choose();
    expect(await screen.findByText(/None of the sales is known to be/)).toBeInTheDocument();
    expect(screen.queryByText(/Same building/)).not.toBeInTheDocument();
    cleanup();
    serve(FLAT, [FOUND]);
    await open();
    choose();
    expect(await screen.findByText(/With the block and parcel in the property's/)).toBeVisible();
  });

  it("asks about the file before its sales are used", async () => {
    const [of] = READ.properties;
    const file: SalesFile = {
      ...{ ...READ, counted: false, left_out: 2, street: "Elm", property_type: "House" },
      cities: ["Acre"],
      apart: [{ parcel: "7-8-9", day: "2026-03-04" }],
      properties: [{ ...(of as SalesFile["properties"][number]), same_city: false }],
    };
    serve(FLAT, [FOUND], undefined, {
      ...file,
      properties: file.properties.map((p) => ({ ...p, other_street: true })),
    });
    await open();
    choose();
    expect(await screen.findByText(/2 sales were left out/)).toBeInTheDocument();
    expect(screen.getByText(/doesn't say how many results/)).toBeInTheDocument();
    expect(screen.getByText(/street Elm, and your home is at Example 1/)).toBeInTheDocument();
    expect(screen.getByText("House")).toBeInTheDocument();
    calculate();
    const save = await screen.findByRole("button", { name: "Save this estimate" });
    expect(save).toBeDisabled();
    const city = screen.getByRole("checkbox", { name: /in Acre, and the property is in Haifa/ });
    fireEvent.click(city);
    expect(save).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: /7-8-9 on 04\/03\/2026/ }));
    expect(save).toBeEnabled();
    fireEvent.click(city);
    expect(save).toBeDisabled();
  });

  it("says when the property has no city to check the file by", async () => {
    const properties = READ.properties.map((p) => ({ ...p, city: null, same_city: null }));
    serve(FLAT, [FOUND], undefined, { ...READ, properties });
    await open();
    choose();
    expect(await screen.findByText(/has no city in its details/)).toBeInTheDocument();
  });

  it("keeps what is typed while a file is being read", async () => {
    serve(FLAT, [FOUND]);
    await open();
    enter(1, "2026-05-01", "60", "1000000");
    choose();
    type(1, /Price/, "1234567");
    await screen.findByText(/2 sales in the file/);
    expect(sale(1).getByLabelText(/Price/)).toHaveValue("1234567");
    expect(sale(3).getByLabelText(/Price/)).toHaveValue("1300000");
  });

  it("asks nothing more about a file once its sales are removed", async () => {
    const apart = [{ parcel: "7-8-9", day: "2026-03-04" }];
    serve(FLAT, [FOUND], undefined, { ...READ, apart });
    await open();
    enter(1, "2026-05-01", "60", "1000000");
    choose();
    await screen.findByRole("checkbox", { name: /7-8-9/ });
    fireEvent.click(screen.getByRole("button", { name: "Remove this file's sales" }));
    expect(screen.queryByRole("group", { name: "About the file" })).not.toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Sale 2" })).not.toBeInTheDocument();
    calculate();
    expect(await screen.findByRole("button", { name: "Save this estimate" })).toBeEnabled();
  });

  it("says why a file can't be used, and keeps what was typed", async () => {
    const details = { reason: "missing_column", column: "X" };
    const body = { code: "sales_invalid", message: "x", details };
    serve(FLAT, [FOUND], undefined, { status: 422, body });
    await open();
    enter(1, "2026-05-01", "60", "1000000");
    choose();
    expect(await screen.findByText(/The column "X" is missing/)).toBeInTheDocument();
    expect(sale(1).getByLabelText(/Price/)).toHaveValue("1000000");
  });

  it("takes no more sales than an estimate can have", async () => {
    const sales = Array.from({ length: 200 }, () => READ.sales[1] as SalesFile["sales"][number]);
    serve(FLAT, [FOUND], undefined, { ...READ, sales });
    await open();
    enter(1, "2026-05-01", "60", "1000000");
    choose();
    expect(await screen.findByText(/takes up to 200 sales/)).toBeInTheDocument();
    expect(screen.queryByRole("group", { name: "Sale 4" })).not.toBeInTheDocument();
    type(1, /Price/, "1100000");
    expect(screen.queryByText(/takes up to 200 sales/)).not.toBeInTheDocument();
  });

  it("keeps the estimate and its answers when a file is refused", async () => {
    const checks: Comparison["checks"] = [
      { key: "area:0", code: "area", sale: 0, other: null, asks: true, ...NONE },
    ];
    const sales = Array.from({ length: 200 }, () => READ.sales[1] as SalesFile["sales"][number]);
    serve(FLAT, [{ ...FOUND, checks }], undefined, { ...READ, sales });
    await open();
    enter(1, "2026-05-01", "60", "1000000");
    calculate();
    fireEvent.click(await screen.findByRole("checkbox", { name: /sale 1 is 60 m²/i }));
    choose();
    expect(await screen.findByText(/takes up to 200 sales/)).toBeInTheDocument();
    expect(screen.getByText("₪1,088,000")).toBeInTheDocument();
    expect(screen.getByRole("checkbox", { name: /sale 1 is 60 m²/i })).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Save this estimate" }));
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
    expect(sent[1]?.body).toMatchObject({ agreed: ["area:0"] });
  });

  it("saves nothing while a file is being read, and reads none while saving", async () => {
    serve(FLAT, [FOUND]);
    const answer = globalThis.fetch;
    const held: Record<string, () => void> = {};
    vi.stubGlobal("fetch", async (request: Request) => {
      const end = new URL(request.url).pathname.split("/").pop() ?? "";
      if (request.method === "POST" && end !== "preview")
        await new Promise<void>((resolve) => {
          held[end] = resolve;
        });
      return answer(request);
    });
    const save = () => screen.getByRole("button", { name: "Save this estimate" });
    await open();
    enter(1, "2026-05-01", "60", "1000000");
    calculate();
    await screen.findByText("₪1,088,000");
    choose();
    await waitFor(() => {
      expect(held.file).toBeDefined();
    });
    expect(save()).toBeDisabled();
    held.file?.();
    await screen.findByText(/2 sales in the file/);
    expect(screen.queryByRole("button", { name: "Save this estimate" })).not.toBeInTheDocument();
    calculate();
    await screen.findByText("₪1,088,000");
    fireEvent.click(save());
    await waitFor(() => {
      expect(held.sales).toBeDefined();
    });
    expect(screen.getByRole("button", { name: READ_BUTTON })).toBeDisabled();
    held.sales?.();
    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    });
  });

  it("reads no file for a property abroad", async () => {
    serve({ ...FLAT, country: "US", currency: "USD" }, [FOUND]);
    await open();
    expect(screen.queryByRole("button", { name: READ_BUTTON })).not.toBeInTheDocument();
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

  it.each([
    ["address", "Sales at this address on nadlan.gov.il"],
    ["street", "Sales in this street on nadlan.gov.il"],
    ["neighborhood", "Sales in this neighbourhood on nadlan.gov.il"],
  ])("says that the link opens the page of the %s", async (view, name) => {
    const url = URL_OF_DEALS.replace("view=address", `view=${view}`);
    serve({ ...FLAT, nadlan_url: url }, [FOUND]);
    renderWithProviders(<RealEstatePage />);
    expect(await screen.findByRole("link", { name })).toHaveAttribute("href", url);
  });

  it("keeps the link pasted in the details", async () => {
    serve({ ...FLAT, values: FLAT.values.map((v) => ({ ...v, ...TYPED })) }, [FOUND], "bad_link");
    renderWithProviders(<RealEstatePage />);
    fireEvent.click(await screen.findByRole("button", { name: "Edit the details of The flat" }));
    const field = screen.getByLabelText("Link to its page on nadlan.gov.il");
    fireEvent.change(field, { target: { value: ` ${URL_OF_DEALS} ` } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(
      await screen.findByText(/isn't a link to an address, a street or a neighbourhood/),
    ).toBeInTheDocument();
    expect(sent[0]?.body).toMatchObject({ nadlan_link: URL_OF_DEALS });
  });
});

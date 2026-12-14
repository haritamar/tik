import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import type { components } from "../../api/schema";
import { createQueryClient, Providers } from "../../app/Providers";
import en from "../../i18n/en.json";
import { CLASSIFICATION } from "../../testing/fakeApi";
import { todayIso } from "../transactions/filters";
import { hundredthsToMajor, SecurityEdits, validPrice } from "./SecurityEdits";
import { validRatio } from "./SecuritySplits";

// The drawer's prices section against a stubbed API (in English).

const s = en.security;
type Security = components["schemas"]["SecurityOut"];

let role: "manage" | "view";
/** What `/api/me` says about the user; null leaves it unanswered (as for a local user). */
let notAdmin: boolean;
let securities: Security[] | "fail";
/** An error code the next write answers with; "unit_mismatch" only while unconfirmed. */
let failWith: string | null;
let mismatch: typeof MISMATCH;
let splits: components["schemas"]["SplitOut"][];
const writes: { method: string; path: string; body: unknown }[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function fund(over: Partial<Security> = {}): Security {
  const name = over.name ?? "Index fund";
  return {
    id: 5,
    name,
    display_names: { he: name, en: name },
    tase_number: "1100000",
    isin: null,
    symbol: null,
    kind: "etf",
    currency: "ILS",
    currency_source: "report",
    price_unit: "agorot",
    ticker: "IS-FF201.TA",
    ticker_origin: "catalog",
    no_ticker: false,
    unit_changed: false,
    last_price_date: "2026-11-12",
    last_price_sources: ["holdings_report", "yfinance"],
    last_price: "10125",
    last_price_unit: "agorot",
    last_price_currency: "ILS",
    abroad_prices: null,
    checked: [],
    overruled_currencies: [],
    ...over,
  };
}

const MISMATCH = {
  code: "unit_mismatch",
  message: "",
  details: {
    nearest_date: "2026-11-12",
    nearest_close: "10125",
    nearest_unit: "agorot",
    nearest_currency: "ILS",
    agorot: true,
  },
};

let isDemo: boolean;

beforeEach(() => {
  role = "manage";
  isDemo = false;
  notAdmin = false;
  securities = [fund()];
  failWith = null;
  mismatch = MISMATCH;
  writes.length = 0;
  splits = [{ security_id: 5, date: "2024-06-01", ratio: "2", source: "yfinance" }];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path.startsWith("/api/securities/5/splits") && request.method === "DELETE") {
        writes.push({ method: "DELETE", path, body: null });
        if (failWith) return json({ code: failWith, message: "", details: {} }, 404);
        splits = splits.filter((x) => !path.endsWith(x.date));
        return new Response(null, { status: 204 });
      }
      if (request.method !== "GET") {
        const body = (await request.json()) as Record<string, unknown>;
        writes.push({ method: request.method, path, body });
        if (failWith === "unit_mismatch" && !body.confirm) return json(mismatch, 422);
        if (failWith && failWith !== "unit_mismatch")
          return json({ code: failWith, message: "", details: {} }, 422);
        if (path === "/api/securities/5/splits") {
          const made = { security_id: 5, date: String(body.date), ratio: String(body.ratio) };
          splits = [...splits, { ...made, source: "manual" }];
          return json(splits[splits.length - 1], 201);
        }
        if (request.method === "PATCH" && "no_ticker" in body) {
          securities = [fund({ ticker: null, ticker_origin: null, no_ticker: !!body.no_ticker })];
          return json(securities[0]);
        }
        if (request.method === "PATCH") {
          const ticker = body.ticker as string | null;
          securities = [fund({ ticker, ticker_origin: ticker ? "set" : null })];
          return json(securities[0]);
        }
        return json(
          {
            security_id: 5,
            date: body.date,
            close: body.close,
            currency: "ILS",
            unit: "agorot",
            source: "manual",
          },
          201,
        );
      }
      if (path === "/api/securities" && securities === "fail")
        return json({ code: "internal_error", message: "", details: {} }, 500);
      const routes: Record<string, unknown> = {
        "/api/portfolios": [{ id: 1, name: "Mine", locale: "en", role, is_demo: isDemo }],
        "/api/securities": securities,
        ...(notAdmin
          ? {
              "/api/me": {
                id: 2,
                email: "a@b.c",
                name: "n",
                locale: "en",
                is_local: false,
                is_admin: false,
              },
            }
          : {}),
        "/api/securities/5/splits": splits,
        "/api/tags": [],
        "/api/securities/5/classification": {
          ...CLASSIFICATION,
          security_id: 5,
        },
        "/api/securities/5/fund": {
          security_id: 5,
          kind: "etf",
          day: "2026-11-28",
          fee: null,
          equity: null,
          fx: null,
          bonds: null,
          manual: null,
        },
      };
      return path in routes ? json(routes[path]) : json({ code: "not_found" }, 404);
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
});

function renderEdits(id = 5, language = "en") {
  window.localStorage.setItem("tik-language", language);
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  return render(
    <Providers queryClient={client} env="test">
      <SecurityEdits securityId={id} />
    </Providers>,
  );
}

const priceField = (unit = "agorot") => screen.getByRole("textbox", { name: `Price, in ${unit}` });

describe("the drawer's prices for a manager who is not the administrator", () => {
  it("offer no edit and say that only the administrator changes a security", async () => {
    notAdmin = true;
    renderEdits();
    expect(await screen.findByText("IS-FF201.TA")).toBeInTheDocument();
    expect((await screen.findAllByText(s.adminOnly)).length).toBeGreaterThan(0);
    expect(screen.queryByRole("button", { name: s.changeTicker })).toBeNull();
    expect(screen.queryByText(s.shared)).toBeNull();
    expect(screen.queryByRole("button", { name: en.fund.enter })).toBeNull();
    expect(screen.queryByRole("button", { name: en.classification.enter })).toBeNull();
  });
});

describe("the drawer's prices", () => {
  it("say where prices come from and the latest one, in its unit", async () => {
    renderEdits();
    expect(await screen.findByText("IS-FF201.TA")).toBeInTheDocument();
    expect(screen.getByText(`· ${s.origins.catalog}`, { exact: false })).toBeInTheDocument();
    expect(screen.getByText("10,125 agorot on 12/11/2026")).toBeInTheDocument();
    expect(
      screen.getByText(`· ${s.sources.holdings_report}, ${s.sources.yfinance}`),
    ).toBeInTheDocument();
    expect(screen.getByText(s.shared)).toBeInTheDocument();
  });

  it("name the security's kind", async () => {
    renderEdits();
    expect(await screen.findByText(s.kinds.etf)).toBeInTheDocument();
    expect(screen.getByText(s.kind)).toBeInTheDocument();
  });

  it("call a bond a bond, with no fund details", async () => {
    securities = [fund({ kind: "bond", ticker: null, ticker_origin: null })];
    renderEdits();
    expect(await screen.findByText(s.kinds.bond)).toBeInTheDocument();
    expect(screen.queryByText(en.fund.title)).toBeNull();
  });

  it("change the ticker for everyone once confirmed", async () => {
    renderEdits();
    fireEvent.click(await screen.findByRole("button", { name: s.changeTicker }));
    expect(screen.getByText(s.tickerNote)).toBeInTheDocument();
    const field = screen.getByRole("textbox", { name: s.tickerLabel });
    expect(field).toHaveValue("IS-FF201.TA");
    fireEvent.change(field, { target: { value: " TLV:IS.FF201X " } });
    fireEvent.click(screen.getByRole("button", { name: s.saveTicker }));
    // Asked first: nothing sent yet, and "Back" returns to the field.
    expect(screen.getByRole("alert")).toHaveTextContent(
      "Change the ticker from IS-FF201.TA to TLV:IS.FF201X?",
    );
    expect(screen.getByRole("alert")).toHaveTextContent(s.pricesGoUnlessSame);
    expect(writes).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: s.back }));
    expect(screen.getByRole("textbox", { name: s.tickerLabel })).toHaveValue(" TLV:IS.FF201X ");
    fireEvent.click(screen.getByRole("button", { name: s.saveTicker }));
    fireEvent.click(screen.getByRole("button", { name: s.confirmChange }));
    expect(await screen.findByText(s.tickerSaved)).toBeInTheDocument();
    expect(writes).toEqual([
      { method: "PATCH", path: "/api/securities/5", body: { ticker: "TLV:IS.FF201X" } },
    ]);
    expect(await screen.findByText(`· ${s.origins.set}`, { exact: false })).toBeInTheDocument();
  });

  it("send nothing for an unchanged ticker, and confirm clearing one", async () => {
    renderEdits();
    fireEvent.click(await screen.findByRole("button", { name: s.changeTicker }));
    fireEvent.change(screen.getByRole("textbox", { name: s.tickerLabel }), {
      target: { value: "is-ff201.ta" },
    });
    fireEvent.click(screen.getByRole("button", { name: s.saveTicker }));
    expect(screen.getByRole("button", { name: s.changeTicker })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: s.changeTicker }));
    fireEvent.click(screen.getByRole("button", { name: s.cancel }));
    expect(writes).toHaveLength(0);

    fireEvent.click(screen.getByRole("button", { name: s.changeTicker }));
    fireEvent.change(screen.getByRole("textbox", { name: s.tickerLabel }), {
      target: { value: "  " },
    });
    fireEvent.click(screen.getByRole("button", { name: s.saveTicker }));
    expect(screen.getByRole("alert")).toHaveTextContent("Clear the ticker IS-FF201.TA?");
    expect(screen.getByRole("alert")).toHaveTextContent(s.pricesGoUnlessSame);
    fireEvent.click(screen.getByRole("button", { name: s.confirmChange }));
    expect(await screen.findByText(s.noTicker)).toBeInTheDocument();
    expect(writes[0]?.body).toEqual({ ticker: null });
  });

  it.each([
    ["set", "IS-FF201.TA"],
    ["catalog", null], // a default stays one
  ])("reset a ticker (%s) whose unit changed, once confirmed", async (origin, sent) => {
    securities = [fund({ ticker_origin: origin, unit_changed: true })];
    renderEdits();
    fireEvent.click(await screen.findByRole("button", { name: s.resetTicker }));
    expect(screen.getByText(/IS-FF201.TA now gives this security's prices/)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent(
      `Reset the ticker IS-FF201.TA? ${s.pricesGo}`,
    );
    fireEvent.click(screen.getByRole("button", { name: s.back }));
    expect(writes).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: s.resetTicker }));
    fireEvent.click(screen.getByRole("button", { name: s.confirmReset }));
    expect(await screen.findByText(s.tickerSaved)).toBeInTheDocument();
    expect(writes).toEqual([
      { method: "PATCH", path: "/api/securities/5", body: { ticker: sent } },
    ]);
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: s.resetTicker })).toBeNull();
    });
  });

  it("reset it by saving the same ticker too, and say prices go with another one", async () => {
    securities = [fund({ ticker_origin: "set", unit_changed: true })];
    renderEdits();
    fireEvent.click(await screen.findByRole("button", { name: s.changeTicker }));
    expect(screen.getByText(s.tickerNoteReset)).toBeInTheDocument();
    const type = (value: string) => {
      fireEvent.change(screen.getByRole("textbox", { name: s.tickerLabel }), { target: { value } });
      fireEvent.click(screen.getByRole("button", { name: s.saveTicker }));
    };
    type("");
    expect(screen.getByRole("alert")).toHaveTextContent(
      `Clear the ticker IS-FF201.TA? ${s.pricesGo}`,
    );
    fireEvent.click(screen.getByRole("button", { name: s.back }));
    type("is-ff201.ta");
    expect(screen.getByRole("alert")).toHaveTextContent("Reset the ticker IS-FF201.TA?");
    fireEvent.click(screen.getByRole("button", { name: s.confirmReset }));
    expect(await screen.findByText(s.tickerSaved)).toBeInTheDocument();
    expect(writes[0]?.body).toEqual({ ticker: "IS-FF201.TA" });
  });

  it("tell a viewer about a changed unit, with nothing to press", async () => {
    role = "view";
    securities = [fund({ unit_changed: true })];
    renderEdits();
    expect(await screen.findByText(/now gives this security's prices/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: s.resetTicker })).toBeNull();
  });

  it("ask before setting a first ticker, and say when tik can't use it", async () => {
    securities = [fund({ ticker: null, ticker_origin: null })];
    failWith = "bad_ticker";
    renderEdits();
    fireEvent.click(await screen.findByRole("button", { name: s.changeTicker }));
    fireEvent.change(screen.getByRole("textbox", { name: s.tickerLabel }), {
      target: { value: "NOPE" },
    });
    fireEvent.click(screen.getByRole("button", { name: s.saveTicker }));
    expect(screen.getByText("Set the ticker to NOPE?", { exact: false })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: s.confirmChange }));
    expect(await screen.findByText(s.errors.bad_ticker)).toBeInTheDocument();
  });

  it("say a security has no Yahoo ticker, and undo that answer (old#565)", async () => {
    securities = [fund({ ticker: null, ticker_origin: null, no_ticker: true })];
    renderEdits();
    expect(await screen.findByText(s.noYahooTicker)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: s.undoNoTicker }));
    expect(await screen.findByText(s.noTicker)).toBeInTheDocument();
    expect(writes).toEqual([
      { method: "PATCH", path: "/api/securities/5", body: { no_ticker: false } },
    ]);
    expect(screen.queryByRole("button", { name: s.undoNoTicker })).not.toBeInTheDocument();
  });

  it("offer no undo once the security has a ticker", async () => {
    securities = [fund({ no_ticker: true })];
    renderEdits();
    expect(await screen.findByText("IS-FF201.TA")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: s.undoNoTicker })).not.toBeInTheDocument();
  });

  it("take a manual price, showing agorot in shekels as it is typed", async () => {
    renderEdits();
    await screen.findByRole("button", { name: s.savePrice });
    fireEvent.click(screen.getByRole("button", { name: s.savePrice }));
    expect(screen.getByText(s.badPrice)).toBeInTheDocument();
    fireEvent.change(priceField(), { target: { value: "0" } });
    fireEvent.click(screen.getByRole("button", { name: s.savePrice }));
    expect(writes).toHaveLength(0);

    fireEvent.change(screen.getByLabelText(s.date), { target: { value: "2026-11-01" } });
    fireEvent.change(priceField(), { target: { value: " 10125.5 " } });
    expect(screen.getByText("= ₪101.26")).toBeInTheDocument(); // a single amount: two decimals
    fireEvent.click(screen.getByRole("button", { name: s.savePrice }));
    expect(await screen.findByText("Saved the price for 01/11/2026.")).toBeInTheDocument();
    expect(writes).toEqual([
      {
        method: "POST",
        path: "/api/securities/5/prices",
        body: { date: "2026-11-01", close: "10125.5", confirm: false },
      },
    ]);
    expect(priceField()).toHaveValue("");
  });

  it("warn about a price in the wrong unit, and save it anyway when asked", async () => {
    failWith = "unit_mismatch";
    renderEdits();
    await screen.findByRole("button", { name: s.savePrice });
    fireEvent.change(priceField(), { target: { value: "101.25" } });
    expect(screen.getByText("= ₪1.01")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: s.savePrice }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "far from the stored price nearest that day, 10,125 agorot on 12/11/2026. Check the unit: agorot or shekels?",
    );
    fireEvent.click(screen.getByRole("button", { name: s.saveAnyway }));
    expect(await screen.findByText(/Saved the price for/)).toBeInTheDocument();
    expect(writes.map((w) => (w.body as { confirm: boolean }).confirm)).toEqual([false, true]);
  });

  it("ask about the price itself when agorot aren't involved", async () => {
    securities = [fund({ currency: "USD", price_unit: "major" })];
    mismatch = {
      ...MISMATCH,
      details: {
        nearest_date: "2026-11-12",
        nearest_close: "12.5",
        nearest_unit: "major",
        nearest_currency: "USD",
        agorot: false,
      },
    };
    failWith = "unit_mismatch";
    renderEdits();
    await screen.findByRole("button", { name: s.savePrice });
    fireEvent.change(priceField("USD"), { target: { value: "1250" } });
    fireEvent.click(screen.getByRole("button", { name: s.savePrice }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "far from the stored price nearest that day, $12.50 on 12/11/2026. Check the price and its unit.",
    );
  });

  it("drop the warning once the price is changed", async () => {
    failWith = "unit_mismatch";
    renderEdits();
    await screen.findByRole("button", { name: s.savePrice });
    fireEvent.change(priceField(), { target: { value: "101.25" } });
    fireEvent.click(screen.getByRole("button", { name: s.savePrice }));
    await screen.findByRole("button", { name: s.saveAnyway });
    fireEvent.change(priceField(), { target: { value: "10125" } });
    expect(screen.queryByRole("button", { name: s.saveAnyway })).toBeNull();
  });

  it("need a date, not in the future and not before 1970", async () => {
    renderEdits();
    const date = await screen.findByLabelText(s.date);
    expect(date).toHaveValue(todayIso());
    fireEvent.change(priceField(), { target: { value: "5" } });
    fireEvent.change(date, { target: { value: "2999-01-01" } });
    expect(screen.getByText(s.futureDate)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: s.savePrice }));
    fireEvent.change(date, { target: { value: "1969-12-31" } });
    expect(screen.getByText(s.earlyDate)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: s.savePrice }));
    fireEvent.change(date, { target: { value: "" } });
    fireEvent.click(screen.getByRole("button", { name: s.savePrice }));
    expect(screen.getByText(s.noDate)).toBeInTheDocument();
    expect(writes).toHaveLength(0);
  });

  it("show the server's date error", async () => {
    failWith = "future_date";
    renderEdits();
    await screen.findByRole("button", { name: s.savePrice });
    fireEvent.change(priceField(), { target: { value: "5" } });
    fireEvent.click(screen.getByRole("button", { name: s.savePrice }));
    expect(await screen.findByRole("alert")).toHaveTextContent(s.errors.future_date);
  });

  it("name a foreign security's unit, and say when tik can't use a price", async () => {
    securities = [fund({ currency: "USD", price_unit: "major", ticker: null })];
    failWith = "bad_price";
    renderEdits();
    expect(await screen.findByText(s.noTicker)).toBeInTheDocument();
    fireEvent.change(priceField("USD"), { target: { value: "12" } });
    fireEvent.click(screen.getByRole("button", { name: s.savePrice }));
    expect(await screen.findByRole("alert")).toHaveTextContent(s.errors.bad_price);
  });

  it("call hundredths of another currency by name", async () => {
    securities = [
      fund({
        currency: "GBP",
        last_price: "512.5",
        last_price_unit: "agorot",
        last_price_currency: "GBP",
      }),
    ];
    renderEdits();
    expect(await screen.findByText("512.5 hundredths of GBP on 12/11/2026")).toBeInTheDocument();
    fireEvent.change(priceField("hundredths of GBP"), { target: { value: "510" } });
    expect(screen.getByText("= £5.10")).toBeInTheDocument();
  });

  it("say quietly where prices came from the same fund's listing abroad", async () => {
    securities = [
      fund({ abroad_prices: { first: "2024-03-01", last: "2025-02-04", place: "london" } }),
    ];
    renderEdits();
    expect(
      await screen.findByText(
        "Prices from 01/03/2024 to 04/02/2025 come from the same fund's listing in London, converted to shekels.",
      ),
    ).toBeInTheDocument();
  });

  it("show no such line when no price came from abroad", async () => {
    securities = [fund()];
    renderEdits();
    await screen.findByText(/10,125/);
    expect(screen.queryByText(/converted to shekels/)).toBeNull();
  });

  it("explain why there's no price form without a currency", async () => {
    securities = [fund({ currency: null })];
    renderEdits();
    expect(await screen.findByText(s.noCurrency)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: s.savePrice })).toBeNull();
  });

  it("let the portfolio correct a currency they picked, but not one a report states", async () => {
    securities = [fund({ currency: "USD", currency_source: "manual" })];
    const first = renderEdits();
    expect(await screen.findByText(s.currencyPicked)).toBeInTheDocument();
    const select = screen.getByRole("combobox", { name: s.currencyLabel });
    expect(select).toHaveValue("USD");
    // The pick itself isn't a change to save.
    expect(screen.getByRole("button", { name: s.currencySave })).toBeDisabled();
    fireEvent.change(select, { target: { value: "EUR" } });
    expect(screen.getByRole("button", { name: s.currencySave })).toBeEnabled();
    first.unmount();
    securities = [fund({ currency: "USD", currency_source: "report" })];
    renderEdits();
    expect(await screen.findByText("USD")).toBeInTheDocument();
    expect(screen.queryByText(s.currencyPicked)).toBeNull();
    expect(screen.queryByRole("combobox", { name: s.currencyLabel })).toBeNull();
  });

  it("let the portfolio change a currency tik only assumed", async () => {
    securities = [fund({ currency: "ILS", currency_source: null })];
    renderEdits();
    expect(await screen.findByText(s.currencyAssumed)).toBeInTheDocument();
    expect(screen.getByRole("combobox", { name: s.currencyLabel })).toHaveValue("ILS");
  });

  it("are read only for a viewer", async () => {
    role = "view";
    securities = [
      fund({
        last_price_date: null,
        last_price_sources: [],
        last_price: null,
        last_price_unit: null,
      }),
    ];
    renderEdits();
    expect(await screen.findByText(s.managerOnly)).toBeInTheDocument();
    expect(screen.getByText(s.noPrice)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: s.changeTicker })).toBeNull();
    expect(screen.queryByRole("button", { name: s.savePrice })).toBeNull();
  });

  it("point to no manager in the demo, which has none", async () => {
    role = "view";
    isDemo = true;
    window.localStorage.setItem("tik-portfolio", "demo");
    renderEdits();
    expect(await screen.findByText(en.demo.fixed)).toBeInTheDocument();
    expect(screen.queryByText(s.managerOnly)).toBeNull();
  });

  it("say when the security can't be found", async () => {
    renderEdits(99);
    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(s.loadError);
    });
  });

  it("offer a retry when the list can't load", async () => {
    securities = "fail";
    renderEdits();
    const retry = await screen.findByRole("button", { name: en.errors.retry });
    securities = [fund()];
    fireEvent.click(retry);
    expect(await screen.findByText("IS-FF201.TA")).toBeInTheDocument();
  });
});

describe("a typed price", () => {
  it("is a positive decimal", () => {
    for (const ok of ["1", "0.5", "101.25", "10125"]) expect(validPrice(ok)).toBe(true);
    for (const bad of ["", "0", "0.00", "-1", "1,5", "1e3", ".5", "abc"])
      expect(validPrice(bad)).toBe(false);
  });

  it("moves from hundredths to whole units without arithmetic", () => {
    expect(hundredthsToMajor("10125")).toBe("101.25");
    expect(hundredthsToMajor("10125.5")).toBe("101.255");
    expect(hundredthsToMajor("100")).toBe("1");
    expect(hundredthsToMajor("5")).toBe("0.05");
    expect(hundredthsToMajor("0.5")).toBe("0.005");
    expect(hundredthsToMajor("12000")).toBe("120");
  });
});

describe("the drawer's stock splits", () => {
  it("list the stored ones, undoing only those recorded by hand", async () => {
    splits = [...splits, { security_id: 5, date: "2025-03-02", ratio: "100", source: "manual" }];
    renderEdits();
    expect(await screen.findByText(/02\/03\/2025: each unit became 100 units/)).toBeInTheDocument();
    expect(screen.getByText(/01\/06\/2024: each unit became 2 units/)).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: /Remove the split/ })).toHaveLength(1);
    fireEvent.click(screen.getByRole("button", { name: "Remove the split of 02/03/2025" }));
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: /Remove the split/ })).not.toBeInTheDocument();
    });
    expect(writes).toEqual([
      { method: "DELETE", path: "/api/securities/5/splits/2025-03-02", body: null },
    ]);
  });

  it("record one after validating and confirming", async () => {
    renderEdits();
    const record = await screen.findByRole("button", { name: s.splitRecord });
    fireEvent.click(record);
    expect(screen.getByText(s.noDate)).toBeInTheDocument();
    expect(screen.getByText(s.splitBadRatio)).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText(new RegExp(s.splitDate)), {
      target: { value: "2025-03-02" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: s.splitRatio }), {
      target: { value: "1" },
    });
    fireEvent.click(screen.getByRole("button", { name: s.splitRecord }));
    expect(screen.getByText(s.splitBadRatio)).toBeInTheDocument();
    fireEvent.change(screen.getByRole("textbox", { name: s.splitRatio }), {
      target: { value: "100" },
    });
    fireEvent.click(screen.getByRole("button", { name: s.splitRecord }));
    expect(screen.getByRole("alert")).toHaveTextContent(
      "from 02/03/2025 each unit became 100 units",
    );
    expect(writes).toHaveLength(0);
    fireEvent.click(screen.getByRole("button", { name: s.confirmChange }));
    expect(await screen.findByText(s.splitSaved)).toBeInTheDocument();
    expect(writes).toEqual([
      {
        method: "POST",
        path: "/api/securities/5/splits",
        body: { date: "2025-03-02", ratio: "100" },
      },
    ]);
    expect(await screen.findByText(/02\/03\/2025: each unit became 100 units/)).toBeInTheDocument();
  });

  it("say what the server refuses and check ratios", async () => {
    failWith = "bad_split";
    renderEdits();
    fireEvent.change(await screen.findByLabelText(new RegExp(s.splitDate)), {
      target: { value: "2025-03-02" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: s.splitRatio }), {
      target: { value: "0.1" },
    });
    fireEvent.click(screen.getByRole("button", { name: s.splitRecord }));
    fireEvent.click(screen.getByRole("button", { name: s.confirmChange }));
    expect(await screen.findByText(s.errors.bad_split)).toBeInTheDocument();
    expect(["100", "0.1", "2.5"].every(validRatio)).toBe(true);
    expect(["", "0", "1", "1.00", "-2", "abc", "1.0000000000001"].some(validRatio)).toBe(false);
  });

  it.each(["viewer", "manager who isn't the administrator"])(
    "are only listed to a %s",
    async (who) => {
      if (who === "viewer") role = "view";
      else notAdmin = true;
      splits = [...splits, { security_id: 5, date: "2025-03-02", ratio: "100", source: "manual" }];
      renderEdits();
      expect(await screen.findByText(who === "viewer" ? s.managerOnly : s.adminOnly)).toBeVisible();
      expect(
        await screen.findByText(/02\/03\/2025: each unit became 100 units/),
      ).toBeInTheDocument();
      expect(screen.getByText(/01\/06\/2024: each unit became 2 units/)).toBeInTheDocument();
      expect(screen.getByText(s.splitsNoteRead)).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Remove the split/ })).toBeNull();
      expect(screen.queryByRole("button", { name: s.splitRecord })).toBeNull();
      expect(screen.queryByLabelText(new RegExp(s.splitDate))).toBeNull();
    },
  );
});

describe("a security with no currency", () => {
  it("tells a manager who isn't the administrator who is asked about it", async () => {
    notAdmin = true;
    securities = [fund({ currency: null, currency_source: null })];
    renderEdits();
    expect(await screen.findByText(s.currencyAsked)).toBeInTheDocument();
    expect(screen.queryByText(s.currencyWhy)).toBeNull();
    expect(screen.queryByRole("combobox", { name: s.currencyLabel })).toBeNull();
  });

  it("points an administrator who only views the portfolio to the question on Data", async () => {
    role = "view";
    securities = [fund({ currency: null, currency_source: null })];
    renderEdits();
    expect(await screen.findByText(s.currencyOnData)).toBeInTheDocument();
  });
});

describe("what a report says otherwise", () => {
  it("is shown as being checked, and what that means for the value", async () => {
    notAdmin = true;
    securities = [
      fund({
        currency: "ILS",
        checked: [
          { field: "currency", value: "USD" },
          { field: "symbol", value: "FND" },
          { field: "kind", value: "bond" },
        ],
      }),
    ];
    renderEdits();
    expect(await screen.findByText(/gives its currency as USD.*uncertain/)).toBeInTheDocument();
    expect(screen.getByText(/gives its symbol as FND/)).not.toHaveTextContent("uncertain");
    expect(screen.getByText(/gives its kind as Bond/)).toBeInTheDocument();
  });

  it.each([
    {
      language: "en",
      text: "Your report gives its currency as USD. The administrator decided that tik uses ILS.",
    },
    {
      language: "he",
      text: "לפי הדוח שלך, המטבע הוא USD. מנהל המערכת החליט ש־tik ישתמש ב־ILS.",
    },
  ])("says quietly that the administrator decided otherwise ($language)", async (c) => {
    securities = [fund({ overruled_currencies: ["USD"] })];
    renderEdits(5, c.language);
    expect(await screen.findByText(c.text)).toBeInTheDocument();
    expect(screen.queryByText(/uncertain|לא ודאי/)).toBeNull();
  });

  it("names every currency the reports state, and says nothing when there is none", async () => {
    securities = [fund({ overruled_currencies: ["USD", "EUR"] })];
    const { unmount } = renderEdits();
    expect(await screen.findByText(/gives its currency as USD and EUR\./)).toBeInTheDocument();
    unmount();
    securities = [fund()];
    renderEdits();
    expect(await screen.findByText("IS-FF201.TA")).toBeInTheDocument();
    expect(screen.queryByText(/administrator decided/)).toBeNull();
  });
});

describe("a currency no report states", () => {
  it.each([
    { source: "manual" as const, text: s.currencyPickedRead },
    { source: null, text: s.currencyAssumedRead },
  ])("isn't called the reader's to change (source: $source)", async ({ source, text }) => {
    notAdmin = true;
    securities = [fund({ currency: "USD", currency_source: source })];
    renderEdits();
    expect(await screen.findByText(text)).toBeInTheDocument();
    expect(screen.queryByRole("combobox", { name: s.currencyLabel })).toBeNull();
  });
});

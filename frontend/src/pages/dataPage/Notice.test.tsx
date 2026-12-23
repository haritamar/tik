import { fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import { fakeApi, portfolioRoutes, renderWithProviders } from "../../testing/fakeApi";
import { distinctNotes, NoteText, trimZeros } from "./Notice";

// tik's messages, translated from their codes (in English, so the strings read as the locale file).

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
  fakeApi(portfolioRoutes());
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
});

describe("NoteText", () => {
  it("writes a message from its code, with dates and amounts as the page shows them", () => {
    renderWithProviders(
      <NoteText
        note={{
          code: "no_new_rows",
          params: { through: "2026-09-30" },
          text: "no new rows: the data is now checked through 2026-09-30",
        }}
      />,
    );
    expect(
      screen.getByText("There are no new rows. The data is now checked through 30/09/2026."),
    ).toBeInTheDocument();
  });

  it("writes the notes about rows an assistant prepared, with its words as plain text", () => {
    const { container } = renderWithProviders(
      <>
        <p>
          <NoteText
            note={{
              code: "added_rows_same_waiting",
              params: { rows: "1, 2", source: "<b>Mail</b> <img src=x>" },
              text: "x",
            }}
          />
        </p>
        <p>
          <NoteText note={{ code: "added_totals_differ", params: { count: 1 }, text: "x" }} />
        </p>
        <p>
          <NoteText note={{ code: "added_totals_differ", params: { count: 3 }, text: "x" }} />
        </p>
        <p>
          <NoteText
            note={{
              code: "added_history_runs_past",
              params: { added_end: "2026-01-31", start: "2026-01-01" },
              text: "x",
            }}
          />
        </p>
      </>,
    );
    // The text itself, not markup, and not text with its characters escaped a second time.
    expect(document.body.textContent).toContain("rows of “<b>Mail</b> <img src=x>”");
    expect(container.querySelector("b, img")).toBeNull();
    expect(screen.getByText(/^A total that the document states doesn't agree/)).toBeInTheDocument();
    expect(screen.getByText(/^3 totals that the document states don't agree/)).toBeInTheDocument();
    expect(
      screen.getByText(/up to 31\/01\/2026, which is past this file's start \(01\/01\/2026\)/),
    ).toBeInTheDocument();
  });

  it("writes both amounts of replaced costs of buying in the property's currency", () => {
    renderWithProviders(
      <NoteText
        note={{
          code: "property_costs_replaced",
          params: { amount: "8000", typed_amount: "50000.00", currency: "USD" },
          text: "x",
        }}
      />,
    );
    expect(
      screen.getByText(
        /costs of buying in this file come to \$8,000\.00\..*instead of the \$50,000\.00 you entered/,
      ),
    ).toBeInTheDocument();
  });

  it("words the notes about payments of the price", () => {
    renderWithProviders(
      <>
        <p>
          <NoteText
            note={{
              code: "property_payments_without_purchase",
              params: { rows: "3, 4" },
              text: "x",
            }}
          />
        </p>
        <p>
          <NoteText
            note={{
              code: "property_payments_above_price",
              params: { amount: "1100000", price: "1000000", currency: "ILS" },
              text: "x",
            }}
          />
        </p>
        <p>
          <NoteText
            note={{
              code: "property_payments_with_saved_above_price",
              params: { amount: "6000", total_amount: "12000", price: "9000", currency: "ILS" },
              text: "x",
            }}
          />
        </p>
      </>,
    );
    expect(screen.getByText(/Rows 3, 4 are payments of the price/)).toBeInTheDocument();
    expect(
      screen.getByText(/come to ₪1,100,000\.00, more than the price of ₪1,000,000\.00/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/come to ₪6,000\.00, and to ₪12,000\.00 with those saved before/),
    ).toBeInTheDocument();
  });

  it("words a mortgage file's notes", () => {
    renderWithProviders(
      <>
        <p>
          <NoteText note={{ code: "mortgage_currency", params: { currency: "USD" }, text: "x" }} />
        </p>
        <p>
          <NoteText
            note={{
              code: "mortgage_notice",
              params: { month: "2023-05-01", amount: "1234.5", currency: "ILS" },
              text: "x",
            }}
          />
        </p>
        <p>
          <NoteText
            note={{
              code: "mortgage_statement",
              params: { day: "2023-12-31", amount: "250000", currency: "ILS" },
              text: "x",
            }}
          />
        </p>
      </>,
    );
    expect(
      screen.getByText(/in shekels, while the property's amounts are all in USD/),
    ).toBeInTheDocument();
    expect(screen.getByText(/notice for 05\/2023: .*1,234\.50.* of interest/)).toBeInTheDocument();
    expect(screen.getByText(/250,000.* still owed on 31\/12\/2023/)).toBeInTheDocument();
  });

  it("formats both amounts when a notice's fees change", () => {
    renderWithProviders(
      <NoteText
        note={{
          code: "mortgage_notice_fees_replaced",
          params: { month: "2023-05-01", amount: "4", old_amount: "3.5", currency: "ILS" },
          text: "x",
        }}
      />,
    );
    expect(screen.getByText(/₪4\.00, replace the .*₪3\.50 saved for 05\/2023/)).toBeInTheDocument();
  });

  it("picks the plural form by count, and the wording by direction", () => {
    renderWithProviders(
      <>
        <p>
          <NoteText note={{ code: "tax_shield_skipped", params: { count: 1 }, text: "x" }} />
        </p>
        <p>
          <NoteText note={{ code: "tax_shield_skipped", params: { count: 3 }, text: "x" }} />
        </p>
        <p>
          <NoteText
            note={{
              code: "statement_restated",
              params: { date: "2026-01-01", amount: "50", direction: "out" },
              text: "x",
            }}
          />
        </p>
        <p>
          <NoteText
            note={{
              code: "statement_restated",
              params: { date: "2026-01-01", amount: "50", direction: "in" },
              text: "x",
            }}
          />
        </p>
      </>,
    );
    expect(screen.getByText("1 tax-shield row was skipped (it isn't cash).")).toBeInTheDocument();
    expect(
      screen.getByText("3 tax-shield rows were skipped (they aren't cash)."),
    ).toBeInTheDocument();
    expect(screen.getByText(/below the previous report's closing balance/)).toBeInTheDocument();
    expect(screen.getByText(/above the previous report's closing balance/)).toBeInTheDocument();
  });

  it.each([
    ["adjustment_typed", "in", /^The ₪1,500\.00 deposit you entered on 30\/12\/2024 is exactly/],
    [
      "adjustment_typed",
      "out",
      /^The ₪1,500\.00 withdrawal you entered on 30\/12\/2024 is exactly/,
    ],
    [
      "adjustment_beside_typed",
      "in",
      /counts the ₪1,500\.00 it added .* one row of exactly ₪1,500/,
    ],
    ["adjustment_beside_typed", "out", /counts the ₪1,500\.00 it took off .* exactly ₪1,500/],
  ])("words %s (%s) with its amount and dates", (code, direction, wording) => {
    const params = {
      date: "2024-12-30",
      start: "2024-01-01",
      end: "2024-12-31",
      amount: "1500",
      direction,
    };
    renderWithProviders(
      <p>
        <NoteText note={{ code, params, text: "x" }} />
      </p>,
    );
    expect(screen.getByText(wording)).not.toHaveTextContent("{{");
  });

  it("says a kind of security in words", () => {
    const { container } = renderWithProviders(
      <NoteText
        note={{
          code: "security_changes_for_all",
          params: { security_id: 7, security_name: "Synthetic 1", field: "kind", value: "bond" },
          text: "x",
        }}
      />,
    );
    expect(container.textContent).toMatch(/The report gives the kind of .*Synthetic 1.* as Bond\./);
  });

  it("names the account a market problem left out", () => {
    renderWithProviders(
      <NoteText
        note={{
          code: "no_rate",
          params: { currency: "EUR", account: "Broker" },
          text: "x",
        }}
      />,
    );
    // The name alone is isolated, and the colon is outside it, on the text's own side.
    const name = screen.getByText("Broker");
    expect(name.tagName).toBe("BDI");
    expect(name.nextSibling?.textContent).toBe(": ");
    expect(screen.getByText(/no EUR exchange rate/i)).toBeInTheDocument();
  });

  it("shows the server's English text for a code it doesn't know", () => {
    renderWithProviders(
      <NoteText note={{ code: "from_a_newer_server", params: {}, text: "Something new" }} />,
    );
    const text = screen.getByText("Something new");
    expect(text).toHaveAttribute("lang", "en");
  });

  it("names a security and opens its details from the name", async () => {
    renderWithProviders(
      <NoteText
        note={{
          code: "currency_unknown",
          params: { security_id: 10, security_name: "Fund A" },
          text: "x",
        }}
      />,
    );
    const link = screen.getByRole("button", { name: "Fund A" });
    expect(screen.queryByRole("dialog")).toBeNull();
    fireEvent.click(link);
    expect(await screen.findByRole("dialog")).toBeInTheDocument();
  });

  it("never mentions a command anywhere in the English or Hebrew wording", async () => {
    const { default: en } = await import("../../i18n/en.json");
    const { default: he } = await import("../../i18n/he.json");
    const strings = (node: unknown): string[] =>
      typeof node === "string"
        ? [node]
        : node && typeof node === "object"
          ? Object.values(node).flatMap(strings)
          : [];
    const command =
      /`|\btik (split|health|import|fetch|ticker|quiet|transfers|price|accounts|report|migrate)\b/;
    for (const text of [...strings(en), ...strings(he)]) expect(text).not.toMatch(command);
    expect(Object.keys(he.notes).length).toBeGreaterThanOrEqual(Object.keys(en.notes).length);
  });
});

describe("helpers", () => {
  it("trims the zeros of an exact decimal, and leaves integers alone", () => {
    expect(trimZeros("30.00000000")).toBe("30");
    expect(trimZeros("0.50")).toBe("0.5");
    expect(trimZeros("100")).toBe("100");
  });

  it("keeps each message once", () => {
    const a = { code: "x", params: { n: 1 }, text: "a" };
    expect(distinctNotes([a, { ...a }, { ...a, params: { n: 2 } }])).toHaveLength(2);
    const rate = { code: "no_rate_at_all", params: { account: "A", currency: "EUR" }, text: "a" };
    const again = { ...rate, params: { currency: "EUR", account: "A" } };
    expect(distinctNotes([rate, again])).toEqual([rate]);
  });
});

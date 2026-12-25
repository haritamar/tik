import { fireEvent, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it } from "vitest";

import type { components } from "../../api/schema";
import en from "../../i18n/en.json";
import { FLAT, renderWithProviders } from "../../testing/fakeApi";
import { MortgageYears } from "./MortgageYears";

type Year = components["schemas"]["MortgageYearOut"];
type Basis = components["schemas"]["MortgageMonthOut"]["basis"];

const month = (n: number, interest: string | null, basis: Basis, paid: string | null = "1500") => ({
  month: `2023-0${String(n)}-01`,
  paid,
  interest,
  basis,
});

const YEAR: Year = {
  year: 2023,
  statement: true,
  prepared: false,
  months: [month(1, "500", "notice"), month(2, null, "unknown"), month(3, null, "unknown")],
  paid: "4500",
  principal: "3000",
  indexation: "20",
  interest: "1490",
  fees: "10",
  rest: "990",
  rest_months: 2,
  difference: "0",
};

const show = (year: Year) => {
  renderWithProviders(<MortgageYears property={FLAT} years={[year]} />);
  fireEvent.click(screen.getByRole("button", { name: new RegExp(`^${String(year.year)}`) }));
  return screen.getAllByRole("row").map((r) => r.textContent);
};

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
});

describe("what a mortgage cost by year", () => {
  it("has each month's interest, and one amount for the months without a notice", () => {
    const rows = show(YEAR);
    expect(screen.getByRole("button")).toHaveTextContent("2023 ₪4,500 paid, of it ₪1,490 interest");
    expect(rows.slice(1)).toEqual([
      "01/2023₪1,500₪500",
      "02/2023₪1,500not known",
      "03/2023₪1,500not known",
    ]);
    expect(screen.getByText(/Interest of the 2 months/)).toHaveTextContent("₪990");
    expect(screen.getByText(/^Principal/)).toHaveTextContent(
      "Principal: ₪3,000. Interest: ₪1,490. Indexation of the interest: ₪20. Fees: ₪10.",
    );
  });

  it("says when an assistant prepared some of the year's documents", () => {
    show(YEAR);
    expect(screen.queryByText(en.realEstate.mortgage.prepared)).toBeNull();
    show({ ...YEAR, year: 2024, prepared: true });
    expect(screen.getByText(en.realEstate.mortgage.prepared)).toBeInTheDocument();
  });

  it("says which month was worked out", () => {
    const months = [month(1, "500", "notice"), month(2, "990", "worked_out")];
    const rows = show({ ...YEAR, months, rest: "0", rest_months: 0 });
    expect(rows[2]).toBe("02/2023₪1,500₪990worked out from the yearly statement");
    expect(screen.queryByText(/without a notice/)).toBeNull();
  });

  it("says that a year without a statement counts only its notices", () => {
    const rows = show({
      ...YEAR,
      statement: false,
      months: [month(1, "500", "notice", null), month(2, null, "unknown", null)],
      paid: null,
      principal: null,
      indexation: null,
      interest: "500",
      rest: "0",
      rest_months: 1,
    });
    expect(rows.slice(1)).toEqual(["01/2023—₪500", "02/2023—not known"]);
    expect(screen.getByText(/statement for this year isn't in yet/)).toBeVisible();
    expect(screen.getByRole("button")).toHaveTextContent("₪500 of interest in the notices");
  });

  it("says when one bank account's notice of a month is missing, or a year has nothing", () => {
    const none = { statement: false, paid: null, principal: null, indexation: null, rest: "0" };
    const rows = show({ ...YEAR, ...none, months: [month(1, "500", "unknown", null)] });
    expect(rows[1]).toContain("₪500at least: another bank account's notice");
    renderWithProviders(
      <MortgageYears
        property={FLAT}
        years={[{ ...YEAR, ...none, year: 2024, months: [month(1, null, "unknown", null)] }]}
      />,
    );
    expect(screen.getByRole("button", { name: /^2024/ })).toHaveTextContent(
      "2024 no statement or notices yet",
    );
  });
});

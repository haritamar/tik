import { fireEvent, screen, waitFor, within } from "@testing-library/react";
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
  requests,
} from "../../testing/fakeApi";
import { FundFeesSection } from "./FundFees";

// Data's "no fee figure" question per held fund, against a stubbed API (in English).

type Question = components["schemas"]["FundFeeQuestionOut"];

function question(over: Partial<Question> = {}): Question {
  return {
    security_id: 5,
    name: "Index fund",
    tase_number: "1234567",
    note: {
      code: "fund_no_fee",
      params: { security_id: 5, security_name: "Index fund" },
      text: "No fee figure for Index fund",
    },
    ask_ticker: false,
    tase_url: "https://market.tase.co.il/he/market_data/security/01234567/major_data",
    maya_url: "https://maya.tase.co.il/he/funds/mutual-funds/1234567",
    yahoo_ticker: null,
    yahoo_url: null,
    ...over,
  };
}

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
});

describe("the fund fee questions", () => {
  it("name the fund, link to look it up, and open its drawer", async () => {
    fakeApi(portfolioRoutes({ "/api/health/funds": [question()] }));
    renderWithProviders(<FundFeesSection />);
    expect(
      await screen.findByRole("heading", { name: en.data.funds.sectionTitle }),
    ).toBeInTheDocument();
    expect(screen.getByText("Index fund")).toBeInTheDocument();
    const tase = screen.getByRole("link", { name: "Look up 1234567 on the TASE site" });
    expect(tase).toHaveAttribute(
      "href",
      "https://market.tase.co.il/he/market_data/security/01234567/major_data",
    );
    expect(tase).toHaveAttribute("target", "_blank");
    expect(screen.getByRole("link", { name: "Look up 1234567 on Maya" })).toHaveAttribute(
      "href",
      "https://maya.tase.co.il/he/funds/mutual-funds/1234567",
    );
    expect(screen.queryByRole("link", { name: /Yahoo/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: en.data.funds.enter }));
    expect(await screen.findByRole("dialog", { name: "Index fund" })).toBeInTheDocument();
  });

  it("are one card for any number of funds, each row with its own name and actions", async () => {
    const many = Array.from({ length: 15 }, (_, i) =>
      question({
        security_id: 100 + i,
        name: `Fund ${String(i)}`,
        tase_number: `10000${String(10 + i)}`,
        tase_url: `https://market.tase.co.il/he/market_data/security/${String(i)}`,
        maya_url: null,
        note: {
          code: "fund_no_fee",
          params: { security_id: 100 + i, security_name: `Fund ${String(i)}` },
          text: "No fee figure",
        },
      }),
    );
    fakeApi(portfolioRoutes({ "/api/health/funds": many }));
    renderWithProviders(<FundFeesSection />);
    expect(await screen.findAllByRole("listitem")).toHaveLength(15);
    expect(screen.getAllByRole("article")).toHaveLength(1);
    expect(screen.getAllByRole("heading")).toHaveLength(1);
    expect(screen.getByText(/these 15 funds/)).toBeInTheDocument();
    const row = screen.getByRole("listitem", { name: "Fund 7" });
    expect(within(row).getByRole("button", { name: "Fund 7" })).toBeInTheDocument();
    expect(within(row).getByRole("button", { name: en.data.funds.enter })).toBeInTheDocument();
    expect(
      within(row).getByRole("link", { name: "Look up 1000017 on the TASE site" }),
    ).toHaveAttribute("href", "https://market.tase.co.il/he/market_data/security/7");
    fireEvent.click(within(row).getByRole("button", { name: en.data.funds.enter }));
    expect(await screen.findByRole("dialog", { name: "Fund 7" })).toBeInTheDocument();
  });

  it("word the Hebrew intro for one, two and many funds", async () => {
    window.localStorage.setItem("tik-language", "he");
    const funds = (n: number) =>
      Array.from({ length: n }, (_, i) =>
        question({ security_id: 200 + i, name: `Fund ${String(i)}` }),
      );
    for (const [n, key] of [
      [1, "why_one"],
      [2, "why_two"],
      [3, "why_other"],
    ] as const) {
      fakeApi(portfolioRoutes({ "/api/health/funds": funds(n) }));
      const { unmount } = renderWithProviders(<FundFeesSection />);
      expect(
        await screen.findByText(he.data.funds[key].replace("{{count}}", String(n))),
      ).toBeInTheDocument();
      unmount();
    }
  });

  it("ask a foreign fund's ticker instead of its fee, with no TASE link", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/health/funds": [
          question({
            ask_ticker: true,
            tase_url: null,
            maya_url: null,
            note: {
              code: "fund_no_ticker",
              params: { security_id: 5, security_name: "Index fund" },
              text: "What is Index fund's ticker?",
            },
          }),
        ],
      }),
    );
    renderWithProviders(<FundFeesSection />);
    expect(await screen.findByText(/ticker\?$/)).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: en.data.funds.enter })).not.toBeInTheDocument();
    expect(screen.getByText(en.data.funds.whyTicker_one)).toBeInTheDocument();
    expect(screen.queryByText(/yearly fee/)).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: en.data.funds.setTicker }));
    expect(await screen.findByRole("dialog", { name: "Index fund" })).toBeInTheDocument();
  });

  it("take the answer that a security has no Yahoo ticker (old#565)", async () => {
    const asked = question({
      ask_ticker: true,
      tase_url: null,
      maya_url: null,
      note: {
        code: "fund_no_ticker",
        params: { security_id: 5, security_name: "Index fund" },
        text: "What is Index fund's ticker?",
      },
    });
    let answered = false;
    fakeApi(
      portfolioRoutes({
        "/api/health/funds": () => (answered ? [] : [asked]),
        "/api/securities/5": () => {
          answered = true;
          return {};
        },
      }),
    );
    renderWithProviders(<FundFeesSection />);
    fireEvent.click(await screen.findByRole("button", { name: en.data.funds.noTicker }));
    await waitFor(() => {
      expect(screen.queryByText("Index fund")).not.toBeInTheDocument();
    });
    const calls = vi.mocked(fetch).mock.calls.map(([r]) => r as Request);
    const patch = calls.find((r) => r.method === "PATCH");
    expect(new URL(patch?.url ?? "").pathname).toBe("/api/securities/5");
    expect(await patch?.json()).toEqual({ no_ticker: true });
  });

  it("take the answer that a security is a bond (#38)", async () => {
    const asked = question({
      ask_ticker: true,
      tase_url: null,
      maya_url: null,
      note: {
        code: "fund_no_ticker",
        params: { security_id: 5, security_name: "Foreign paper" },
        text: "What is Foreign paper's ticker?",
      },
    });
    let answered = false;
    fakeApi(
      portfolioRoutes({
        "/api/health/funds": () => (answered ? [] : [asked]),
        "/api/health/kinds": () => {
          answered = true;
          return {};
        },
      }),
    );
    renderWithProviders(<FundFeesSection />);
    fireEvent.click(await screen.findByRole("button", { name: en.data.funds.isBond }));
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: en.data.funds.isBond })).not.toBeInTheDocument();
    });
    const calls = vi.mocked(fetch).mock.calls.map(([r]) => r as Request);
    const post = calls.find((r) => r.method === "POST");
    expect(new URL(post?.url ?? "").pathname).toBe("/api/health/kinds");
    expect(await post?.json()).toEqual({ security_id: 5, kind: "bond", replaces: null });
  });

  it("offer the no-ticker answer only to the administrator, and only for the ticker question", async () => {
    const ticker = question({
      security_id: 6,
      name: "Abroad",
      ask_ticker: true,
      note: {
        code: "fund_no_ticker",
        params: { security_id: 6, security_name: "Abroad" },
        text: "What is Abroad's ticker?",
      },
    });
    fakeApi(portfolioRoutes({ "/api/health/funds": [question(), ticker] }));
    const { unmount } = renderWithProviders(<FundFeesSection />);
    expect(await screen.findAllByRole("button", { name: en.data.funds.noTicker })).toHaveLength(1);
    unmount();
    fakeApi(
      portfolioRoutes({
        "/api/health/funds": [ticker],
        "/api/me": {
          id: 2,
          email: "a@b.c",
          name: "n",
          locale: "en",
          is_local: false,
          is_admin: false,
        },
      }),
    );
    renderWithProviders(<FundFeesSection />);
    expect(await screen.findByText("Abroad")).toBeInTheDocument();
    await waitFor(() => {
      expect(requests.map((u) => u.pathname)).toContain("/api/me");
    });
    await new Promise((resolve) => setTimeout(resolve, 50)); // the answer to /api/me lands
    expect(screen.queryByRole("button", { name: en.data.funds.noTicker })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: en.data.funds.isBond })).not.toBeInTheDocument();
  });

  it("link a foreign fund held at an Israeli bank to Yahoo, not to TASE (old#573)", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/health/funds": [
          question({
            tase_number: "71234567",
            tase_url: null,
            maya_url: null,
            yahoo_ticker: "VUSD.L",
            yahoo_url: "https://finance.yahoo.com/quote/VUSD.L/",
          }),
        ],
      }),
    );
    renderWithProviders(<FundFeesSection />);
    const yahoo = await screen.findByRole("link", { name: "Look up VUSD.L on Yahoo Finance" });
    expect(yahoo).toHaveAttribute("href", "https://finance.yahoo.com/quote/VUSD.L/");
    expect(yahoo).toHaveAttribute("target", "_blank");
    expect(screen.getAllByRole("link")).toHaveLength(1);
    expect(screen.queryByText(/71234567/)).not.toBeInTheDocument();
  });

  it("give a foreign fund with no ticker no link at all", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/health/funds": [
          question({ tase_number: "71234567", tase_url: null, maya_url: null }),
        ],
      }),
    );
    renderWithProviders(<FundFeesSection />);
    expect(await screen.findByText("Index fund")).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("word the Yahoo link in Hebrew", async () => {
    window.localStorage.setItem("tik-language", "he");
    fakeApi(
      portfolioRoutes({
        "/api/health/funds": [
          question({
            tase_url: null,
            maya_url: null,
            yahoo_ticker: "VOO",
            yahoo_url: "https://finance.yahoo.com/quote/VOO/",
          }),
        ],
      }),
    );
    renderWithProviders(<FundFeesSection />);
    expect(
      await screen.findByRole("link", {
        name: he.data.funds.lookupYahoo.replace("{{ticker}}", "VOO"),
      }),
    ).toHaveAttribute("href", "https://finance.yahoo.com/quote/VOO/");
  });

  it("leave out the links a fund has no number for", async () => {
    fakeApi(
      portfolioRoutes({
        "/api/health/funds": [question({ tase_number: null, tase_url: null, maya_url: null })],
      }),
    );
    renderWithProviders(<FundFeesSection />);
    expect(await screen.findByText("Index fund")).toBeInTheDocument();
    expect(screen.queryByRole("link")).not.toBeInTheDocument();
  });

  it("show nothing without questions, on a failure, or for a viewer", async () => {
    fakeApi(portfolioRoutes({ "/api/health/funds": [] }));
    const { unmount } = renderWithProviders(<FundFeesSection />);
    await screen.findByText("", { selector: "body" });
    expect(screen.queryByRole("heading")).not.toBeInTheDocument();
    unmount();

    fakeApi(portfolioRoutes({ "/api/health/funds": failure() }));
    const second = renderWithProviders(<FundFeesSection />);
    await vi.waitFor(() => {
      expect(screen.queryByRole("heading")).not.toBeInTheDocument();
    });
    second.unmount();

    fakeApi(
      portfolioRoutes({
        "/api/portfolios": [{ ...PORTFOLIOS[0], role: "view" }],
        "/api/health/funds": [question()],
      }),
    );
    renderWithProviders(<FundFeesSection />);
    await vi.waitFor(() => {
      expect(screen.queryByRole("heading")).not.toBeInTheDocument();
    });
  });
});

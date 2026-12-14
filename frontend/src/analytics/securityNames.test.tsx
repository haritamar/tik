import { fireEvent, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../api/client";
import type { components } from "../api/schema";
import { rememberLanguage } from "../i18n";
import { useLanguage } from "../i18n/LanguageProvider";
import { AllocationPage } from "../pages/allocation/AllocationPage";
import { NoteText } from "../pages/dataPage/Notice";
import { SecurityEdits } from "../pages/returns/SecurityEdits";
import {
  ALLOCATION,
  fakeApi,
  portfolioRoutes,
  renderWithProviders,
  SECURITIES,
} from "../testing/fakeApi";
import { Approximate } from "./Approximate";

// Security 10 is an ETF that TASE's lists name in both languages; 12 a share, in Hebrew only.
const HE = "קרן סל עולם";
const NAMES: Record<number, components["schemas"]["DisplayNamesOut"]> = {
  10: { he: HE, en: "World Official ETF" },
  12: { he: "מניה", en: "A share" },
};
const LISTED = SECURITIES.map((s) => ({ ...s, display_names: NAMES[s.id] ?? s.display_names }));

function Switch() {
  const { setLanguage } = useLanguage();
  return (
    <button
      onClick={() => {
        setLanguage("en");
      }}
    >
      to English
    </button>
  );
}

beforeEach(() => {
  fakeApi(
    portfolioRoutes({
      "/api/securities": LISTED,
      "/api/analytics/allocation": {
        ...ALLOCATION,
        by_manager: [
          { key: "direct:12", name: "A share", security_id: 12, value: "100", share: 0.6 },
          { key: "manager:beta", name: "Beta", security_id: null, value: "50", share: 0.4 },
        ],
      },
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
  window.history.replaceState(null, "", "/");
});

describe("a security's name", () => {
  const note = {
    code: "same_fund",
    params: {
      security_id: 10,
      security_name: "WRLD.ETF",
      other_id: 99,
      other_name: "Not listed",
      broker: "",
      other_broker: "",
    },
    text: "x",
  };

  it("is the official one in the UI's language, and the report's where there is none", async () => {
    renderWithProviders(
      <>
        <Switch />
        <NoteText note={note} />
      </>,
    );
    expect(await screen.findByRole("button", { name: HE })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Not listed" })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "to English" }));
    expect(await screen.findByRole("button", { name: "World Official ETF" })).toBeInTheDocument();
  });

  it("keeps its number where the server adds one", async () => {
    renderWithProviders(
      <Approximate
        entries={[
          {
            what: "price",
            name: "WRLD.ETF (1234567)",
            kind: "estimated",
            days: 2,
            first: "2026-11-05",
            last: "2026-11-06",
            security_id: 10,
            as_of: null,
            in_value: false,
          },
        ]}
      />,
    );
    expect(await screen.findByText(`${HE} (1234567)`)).toBeInTheDocument();
  });

  it("names a share's slice by manager as everywhere else", async () => {
    renderWithProviders(<AllocationPage />);
    fireEvent.click(await screen.findByRole("button", { name: "מנהל" }));
    const split = await screen.findByRole("region", { name: "חשיפה לפי מנהל" });
    expect(await within(split).findByText("מניה")).toBeInTheDocument();
    expect(within(split).getByText("Beta")).toBeInTheDocument();
  });

  it("says nothing of the report's name when only what can't be seen differs", async () => {
    const [first] = LISTED.filter((x) => x.id === 10);
    if (!first) throw new Error("no security 10");
    const same = { ...first, name: "MTF  סל", display_names: { he: "\u200fMTF סל", en: "x" } };
    fakeApi(portfolioRoutes({ "/api/securities": [same] }));
    renderWithProviders(<SecurityEdits securityId={10} />);
    expect(await screen.findByText("סימול")).toBeInTheDocument();
    expect(screen.queryByText("השם בדוחות")).not.toBeInTheDocument();
  });

  it("leaves the report's name in its details, only where it differs", async () => {
    const { unmount } = renderWithProviders(<SecurityEdits securityId={10} />);
    expect(await screen.findByText("השם בדוחות")).toBeInTheDocument();
    expect(screen.getByText("World ETF")).toBeInTheDocument();
    unmount();
    rememberLanguage("en");
    renderWithProviders(<SecurityEdits securityId={12} />);
    expect(await screen.findByText("Ticker")).toBeInTheDocument();
    expect(screen.queryByText("Name in the reports")).not.toBeInTheDocument();
  });
});

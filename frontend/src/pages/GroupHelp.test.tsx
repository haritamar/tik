import { fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import en from "../i18n/en.json";
import { fakeApi, portfolioRoutes, renderWithProviders } from "../testing/fakeApi";
import { GroupHelp } from "./GroupHelp";

beforeEach(() => {
  window.localStorage.setItem("tik-language", "en");
  fakeApi(portfolioRoutes());
});

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
});

describe("GroupHelp", () => {
  it("opens and closes on a tap, naming both groups and what each holds", () => {
    renderWithProviders(<GroupHelp />);
    const button = screen.getByRole("button", { name: en.analytics.groupHelp.button });
    expect(button).toHaveAttribute("aria-expanded", "false");
    // Hidden until asked for, so a screen reader doesn't read it twice.
    expect(screen.getByText(en.analytics.groupHelp.investments)).not.toBeVisible();
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByText(en.analytics.groupHelp.investments)).toBeVisible();
    expect(screen.getByText("Liquid investments")).toBeInTheDocument();
    expect(screen.getByText("Retirement savings")).toBeInTheDocument();
    expect(screen.getByText(en.analytics.groupHelp.investments)).toBeInTheDocument();
    expect(screen.getByText(en.analytics.groupHelp.retirement)).toBeInTheDocument();
    fireEvent.click(button);
    expect(button).toHaveAttribute("aria-expanded", "false");
  });
});

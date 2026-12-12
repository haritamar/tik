import { act, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import he from "../i18n/he.json";
import { fakeApi, PORTFOLIOS, renderWithProviders } from "../testing/fakeApi";
import { Splash } from "./Splash";

describe("the first-load screen", () => {
  beforeEach(() => {
    window.location.hash = "#/";
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows the wordmark, and the connecting line only when slow", () => {
    const { rerender } = renderWithProviders(<Splash slow={false} />);
    expect(screen.getByRole("status", { name: "tik" })).toBeInTheDocument();
    expect(screen.queryByText(/./, { selector: "p" })).toBeNull();
    rerender(<Splash slow />);
    expect(screen.getByText("מתחבר לשרת…")).toBeInTheDocument();
  });

  it("covers the app while the first /api/me is pending, the line after a second", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let answer: (r: Response) => void = () => undefined;
    const pending = new Promise<Response>((resolve) => {
      answer = resolve;
    });
    fakeApi({ "/api/portfolios": PORTFOLIOS });
    const answered = vi.mocked(fetch).getMockImplementation();
    vi.stubGlobal(
      "fetch",
      vi.fn((request: Request) =>
        new URL(request.url).pathname === "/api/me" ? pending : answered?.(request),
      ),
    );
    renderWithProviders(<App />);
    expect(screen.getByRole("status", { name: "tik" })).toBeInTheDocument();
    expect(screen.queryByText(he.app.connecting)).toBeNull();
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1100);
    });
    expect(screen.getByText(he.app.connecting)).toBeInTheDocument();
    answer(
      new Response(
        JSON.stringify({
          id: 1,
          email: "a@b.c",
          name: "n",
          locale: "he",
          is_local: true,
          is_admin: true,
        }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      ),
    );
    await vi.waitFor(() => {
      expect(screen.queryByRole("status", { name: "tik" })).toBeNull();
    });
  });
});

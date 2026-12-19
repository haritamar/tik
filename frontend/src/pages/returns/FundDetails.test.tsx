import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import type { components } from "../../api/schema";
import { createQueryClient, Providers } from "../../app/Providers";
import en from "../../i18n/en.json";
import { FundDetails, validPercent } from "./FundDetails";

// The drawer's fund details against a stubbed API (in English). Invented figures only.

type Details = components["schemas"]["FundDetailsOut"];
type Figure = components["schemas"]["FundFigureOut"];
const f = en.fund;

function figure(over: Partial<Figure> = {}): Figure {
  return { pct: "0.85", basis: "tase_list", estimated: false, as_of: null, detail: null, ...over };
}

function details(over: Partial<Details> = {}): Details {
  return {
    security_id: 5,
    kind: "mutual_fund",
    day: "2026-11-28",
    fee: figure({ as_of: "2026-11-20" }),
    equity: figure({ pct: "40", basis: "band", estimated: true, detail: "3" }),
    fx: null,
    bonds: null,
    manual: null,
    ...over,
  };
}

let role: "manage" | "view";
let current: Details;
let failWith: string | null;
const writes: { method: string; body: unknown }[] = [];

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

beforeEach(() => {
  role = "manage";
  current = details();
  failWith = null;
  writes.length = 0;
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const path = new URL(request.url).pathname;
      if (path === "/api/portfolios") return json([{ id: 1, name: "Mine", locale: "en", role }]);
      if (path !== "/api/securities/5/fund") return json({ code: "not_found" }, 404);
      if (request.method === "GET") return json(current);
      const body =
        request.method === "PUT" ? ((await request.json()) as Record<string, string>) : null;
      writes.push({ method: request.method, body });
      if (failWith) return json({ code: failWith, message: "", details: {} }, 422);
      current =
        body === null
          ? details({ manual: null })
          : details({
              fee: body.fee_pct ? figure({ pct: body.fee_pct, basis: "manual" }) : null,
              manual: {
                fee_pct: body.fee_pct ?? null,
                equity_exposure_pct: body.equity_exposure_pct ?? null,
                fx_exposure_pct: body.fx_exposure_pct ?? null,
                bond_exposure_pct: body.bond_exposure_pct ?? null,
                source_url: body.source_url ?? null,
                as_of: body.as_of ?? null,
              },
            });
      return json(current);
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  setCurrentPortfolio(null);
  window.localStorage.clear();
});

function renderDetails(kind: "etf" | "mutual_fund" = "mutual_fund") {
  window.localStorage.setItem("tik-language", "en");
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false } });
  return render(
    <Providers queryClient={client} env="test">
      <FundDetails securityId={5} kind={kind} />
    </Providers>,
  );
}

describe("a fund's details", () => {
  it("show each figure with its basis, the estimated label, and unknown for the rest", async () => {
    renderDetails();
    expect(await screen.findByText("0.85%")).toBeInTheDocument();
    expect(screen.getByText(f.title)).toBeInTheDocument();
    expect(screen.getByText(`· ${f.basis.tase_list} · as of 20/11/2026`)).toBeInTheDocument();
    expect(screen.getByText("40%")).toBeInTheDocument();
    expect(screen.getByText(`· ${f.basis.band}`)).toBeInTheDocument();
    // Only the band is a guess: one label, and the figure with no source is unknown, not 0%.
    expect(screen.getAllByText(`· ${f.estimated}`)).toHaveLength(1);
    expect(screen.getByText(f.unknown)).toBeInTheDocument();
    expect(screen.queryByText(f.bonds)).not.toBeInTheDocument();
    expect(screen.queryByText("0%")).not.toBeInTheDocument();
  });

  it("show bonds when the resolver has them, and the manual source link", async () => {
    current = details({
      bonds: figure({ pct: "30", basis: "funder", as_of: "2026-11-01" }),
      manual: {
        fee_pct: "0.85",
        equity_exposure_pct: null,
        fx_exposure_pct: null,
        bond_exposure_pct: null,
        source_url: "https://example.com/sheet",
        as_of: null,
      },
    });
    renderDetails();
    expect(await screen.findByText(f.bonds)).toBeInTheDocument();
    expect(screen.getByText("30%")).toBeInTheDocument();
    expect(screen.getByText("https://example.com/sheet")).toBeInTheDocument();
  });

  it("let a manager save an entry, sending blanks as no figure", async () => {
    renderDetails();
    fireEvent.click(await screen.findByRole("button", { name: f.enter }));
    expect(screen.getByText(f.feeHintMutual)).toBeInTheDocument();
    fireEvent.change(screen.getByRole("textbox", { name: f.feeLabel }), {
      target: { value: " 1.1 " },
    });
    fireEvent.change(screen.getByRole("textbox", { name: f.bondsLabel }), {
      target: { value: "25" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: f.urlLabel }), {
      target: { value: "https://example.com/x" },
    });
    fireEvent.click(screen.getByRole("button", { name: f.save }));
    expect(await screen.findByText(f.saved)).toBeInTheDocument();
    expect(writes).toEqual([
      {
        method: "PUT",
        body: {
          fee_pct: "1.1",
          equity_exposure_pct: null,
          fx_exposure_pct: null,
          bond_exposure_pct: "25",
          source_url: "https://example.com/x",
          as_of: null,
        },
      },
    ]);
    expect(await screen.findByText("1.1%")).toBeInTheDocument();
    expect(screen.getByText(`· ${f.basis.manual}`)).toBeInTheDocument();
  });

  it("word the ETF's fee field for an ETF, and refuse a typed non-number before sending", async () => {
    renderDetails("etf");
    fireEvent.click(await screen.findByRole("button", { name: f.enter }));
    expect(screen.getByText(f.feeHintEtf)).toBeInTheDocument();
    fireEvent.change(screen.getByRole("textbox", { name: f.feeLabel }), {
      target: { value: "abc" },
    });
    fireEvent.click(screen.getByRole("button", { name: f.save }));
    expect(await screen.findByText(f.badNumber)).toBeInTheDocument();
    expect(writes).toEqual([]);
  });

  it("refuse a typed non-number in the bond exposure before sending", async () => {
    renderDetails();
    fireEvent.click(await screen.findByRole("button", { name: f.enter }));
    fireEvent.change(screen.getByRole("textbox", { name: f.bondsLabel }), {
      target: { value: "lots" },
    });
    fireEvent.click(screen.getByRole("button", { name: f.save }));
    expect(await screen.findByText(f.badNumber)).toBeInTheDocument();
    expect(writes).toEqual([]);
  });

  it("show the server's refusal in words", async () => {
    failWith = "bad_fee";
    renderDetails();
    fireEvent.click(await screen.findByRole("button", { name: f.enter }));
    fireEvent.change(screen.getByRole("textbox", { name: f.feeLabel }), {
      target: { value: "50" },
    });
    fireEvent.click(screen.getByRole("button", { name: f.save }));
    expect(await screen.findByRole("alert")).toHaveTextContent(f.errors.bad_fee);
  });

  it("clear the entry so the other sources show again", async () => {
    current = details({
      fee: figure({ basis: "manual" }),
      manual: {
        fee_pct: "0.85",
        equity_exposure_pct: null,
        fx_exposure_pct: null,
        bond_exposure_pct: null,
        source_url: null,
        as_of: null,
      },
    });
    renderDetails();
    fireEvent.click(await screen.findByRole("button", { name: f.edit }));
    expect(screen.getByRole("textbox", { name: f.feeLabel })).toHaveValue("0.85");
    fireEvent.click(screen.getByRole("button", { name: f.clear }));
    await waitFor(() => {
      expect(writes).toEqual([{ method: "DELETE", body: null }]);
    });
    expect(await screen.findByRole("button", { name: f.enter })).toBeInTheDocument();
  });

  it("are read-only for a viewer", async () => {
    role = "view";
    renderDetails();
    expect(await screen.findByText("0.85%")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: f.enter })).not.toBeInTheDocument();
  });

  it("say so when the figures can't be loaded", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn((request: Request) =>
        Promise.resolve(
          new URL(request.url).pathname === "/api/portfolios"
            ? json([{ id: 1, name: "Mine", locale: "en", role }])
            : json({ code: "internal_error", message: "", details: {} }, 500),
        ),
      ),
    );
    renderDetails();
    expect(await screen.findByText(en.errors.load)).toBeInTheDocument();
  });
});

describe("validPercent", () => {
  it("accepts empty and plain decimals only", () => {
    for (const ok of ["", " ", "0", "0.85", "-300", " 12.5 "]) expect(validPercent(ok)).toBe(true);
    for (const bad of ["abc", "1e2", "1,5", ".5", "1."]) expect(validPercent(bad)).toBe(false);
  });
});

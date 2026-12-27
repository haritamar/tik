import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { setCurrentPortfolio } from "../../api/client";
import type { components } from "../../api/schema";
import { createQueryClient, Providers } from "../../app/Providers";
import en from "../../i18n/en.json";
import type { Security } from "../dataPage/dataApi";
import { SuggestChange } from "./SuggestChange";

// The suggested changes in a security's details, against a stubbed API (in English).

type Schemas = components["schemas"];
type Suggestions = Schemas["SuggestionsOut"];
type Mine = Schemas["SuggestionOut"];

const s = en.suggestions;
const PAGE = "https://fund.example.com/fees";
const SECURITY = {
  id: 5,
  name: "Index fund",
  report_name: "Index fund",
  display_names: { he: "Index fund", en: "Index fund" },
  currency: "ILS",
  price_unit: "agorot",
} as Security;

let found: Suggestions | "fail";
let role: "manage" | "view";
let isAdmin: boolean;
let isDemo: boolean;
let failWith: string | null;
let sent: unknown[];
let asked: string[];
let taken: string[];

const fact = (value: string, over: Partial<Schemas["FactOut"]> = {}): Schemas["FactOut"] => ({
  value,
  day: null,
  unit: null,
  currency: null,
  ...over,
});
const mine = (over: Partial<Mine> = {}): Mine => ({
  id: 1,
  field: "fee",
  suggested: fact("0.5"),
  link: PAGE,
  reason: "",
  sent_at: "2026-12-01T08:00:00Z",
  status: "waiting",
  ...over,
});

beforeEach(() => {
  found = {
    fields: ["ticker", "currency", "price", "split", "fee", "asset_class", "region", "manager"],
    choices: { asset_class: ["stocks", "guaranteed_bonds"], region: ["israel"] },
    managers: ["SIGMA"],
    mine: [],
    approved: [],
  };
  role = "manage";
  isAdmin = isDemo = false;
  failWith = null;
  sent = [];
  asked = [];
  taken = [];
  window.localStorage.setItem("tik-language", "en");
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      const json = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), {
          status,
          headers: { "Content-Type": "application/json" },
        });
      const path = new URL(request.url).pathname;
      if (path === "/api/portfolios")
        return json([{ id: 1, name: "Mine", locale: "en", role, is_demo: isDemo }]);
      if (path === "/api/me")
        return json({ id: 2, locale: "en", is_local: false, is_admin: isAdmin });
      if (request.method === "DELETE" && found !== "fail") {
        taken.push(path);
        found = { ...found, mine: [mine({ status: failWith ? "accepted" : "withdrawn" })] };
        if (failWith) return json({ code: failWith, message: "", details: {} }, 409);
        return json(found);
      }
      if (path !== "/api/securities/5/suggestions" || found === "fail")
        return json({ code: "internal_error", message: "", details: {} }, 500);
      asked.push(request.method);
      if (request.method === "POST") {
        sent.push(await request.json());
        if (failWith) return json({ code: failWith, message: "", details: {} }, 422);
        found = { ...found, mine: [mine()] };
        return json(found, 201);
      }
      return json(found);
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  window.localStorage.clear();
  setCurrentPortfolio(null);
});

function show() {
  return render(
    <Providers queryClient={createQueryClient()} env="test">
      <SuggestChange security={SECURITY} />
    </Providers>,
  );
}

async function open() {
  show();
  fireEvent.click(await screen.findByRole("button", { name: s.suggest }));
}

const type = (label: string | RegExp, value: string) => {
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
};
const pick = (field: string) => {
  type(s.fieldLabel, field);
};
const send = () => {
  fireEvent.click(screen.getByRole("button", { name: s.send }));
};

describe("suggesting a change to a security", () => {
  it("sends a value with its link, and shows where it stands", async () => {
    await open();
    expect(screen.getByText(s.formNote)).toBeInTheDocument();
    pick("fee");
    type(/Yearly fee/, " 0.5 ");
    type(s.linkLabel, PAGE);
    type(s.reasonLabel, "The leaflet");
    send();
    expect(await screen.findByText(s.sent)).toBeInTheDocument();
    expect(sent).toEqual([
      {
        field: "fee",
        value: "0.5",
        day: null,
        unit: null,
        link: PAGE,
        reason: "The leaflet",
        replaces: null,
      },
    ]);
    const list = screen.getByRole("list", { name: s.mine });
    expect(list).toHaveTextContent("Yearly fee: 0.5%");
    expect(list).toHaveTextContent(s.statuses.waiting);
  });

  it("asks for a price's day and unit, and checks before sending", async () => {
    await open();
    pick("price");
    send();
    expect(screen.getByText(s.badValue)).toBeInTheDocument();
    expect(screen.getByText(en.security.noDate)).toBeInTheDocument();
    expect(screen.getByText(s.errors.bad_link)).toBeInTheDocument();
    type(en.security.date, "2999-01-01");
    expect(screen.getByText(en.security.futureDate)).toBeInTheDocument();
    type(en.security.date, "1950-01-01");
    expect(screen.getByText(en.security.earlyDate)).toBeInTheDocument();
    type(s.fields.price, "101.25");
    type(s.linkLabel, PAGE);
    send();
    expect(sent).toEqual([]);
    type(en.security.date, "2025-02-03");
    type(s.unit, "major");
    send();
    await waitFor(() => {
      expect(sent).toEqual([
        {
          field: "price",
          value: "101.25",
          day: "2025-02-03",
          unit: "major",
          link: PAGE,
          reason: "",
          replaces: null,
        },
      ]);
    });
  });

  it.each([
    ["asset_class", s.fields.asset_class, "guaranteed_bonds", s.guaranteedBonds],
    ["region", s.fields.region, "israel", en.classification.region.israel],
    ["manager", s.fields.manager, "SIGMA", "SIGMA"],
    ["currency", s.fields.currency, "USD", "US Dollar (USD)"],
  ])("offers a list for the %s", async (field, label, value, text) => {
    await open();
    pick(field);
    expect(within(screen.getByLabelText(label)).getByText(text)).toHaveValue(value);
    type(label, value);
    type(s.linkLabel, PAGE);
    send();
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]).toMatchObject({ field, value, day: null, unit: null });
  });

  it.each([
    ["kind", "bond", en.data.funds.isBond],
    ["no_ticker", "yes", en.data.funds.noTicker],
  ] as const)(
    "sends the ticker question's answer %s with no value to pick",
    async (field, value, text) => {
      const options = found as Suggestions;
      found = {
        ...options,
        fields: [...options.fields, "kind", "no_ticker"],
        choices: { ...options.choices, kind: ["bond"], no_ticker: ["yes"] },
      };
      await open();
      expect(within(screen.getByLabelText(s.fieldLabel)).getByText(text)).toHaveValue(field);
      pick(field);
      expect(screen.getAllByRole("combobox")).toHaveLength(1);
      type(s.linkLabel, PAGE);
      send();
      await waitFor(() => {
        expect(sent).toHaveLength(1);
      });
      expect(sent[0]).toMatchObject({ field, value, day: null, unit: null });
    },
  );

  it("drops the ticker question's answer once the ticker isn't asked", async () => {
    const before = found as Suggestions;
    const bond = mine({ id: 7, field: "kind", suggested: fact("bond") });
    found = {
      ...before,
      fields: [...before.fields, "kind"],
      choices: { ...before.choices, kind: ["bond"] },
      mine: [bond],
    };
    show();
    fireEvent.click(await screen.findByRole("button", { name: new RegExp(s.correct) }));
    expect(screen.getByLabelText(s.fieldLabel)).toHaveValue("kind");
    failWith = "ticker_not_asked";
    found = { ...before, mine: [{ ...bond, status: "ended" }] };
    send();
    expect(await screen.findByRole("alert")).toHaveTextContent(s.errors.ticker_not_asked);
    await waitFor(() => {
      expect(screen.getByLabelText(s.fieldLabel)).toHaveValue("ticker");
    });
    expect(screen.queryByText(en.data.funds.isBond)).toBeNull();
    expect(screen.getByLabelText(s.fields.ticker)).toHaveValue("");
    send();
    expect(sent).toHaveLength(1);
  });

  it("corrects an answer to the ticker question with a ticker", async () => {
    const before = found as Suggestions;
    found = {
      ...before,
      fields: [...before.fields, "kind"],
      choices: { ...before.choices, kind: ["bond"] },
      mine: [mine({ id: 7, field: "kind", suggested: fact("bond") })],
    };
    show();
    fireEvent.click(await screen.findByRole("button", { name: new RegExp(s.correct) }));
    pick("ticker");
    send();
    expect(screen.getByText(s.badValue)).toBeInTheDocument();
    type(s.fields.ticker, "ABC");
    send();
    await waitFor(() => {
      expect(sent).toHaveLength(1);
    });
    expect(sent[0]).toMatchObject({ field: "ticker", value: "ABC", replaces: 7 });
  });

  it.each([
    ["ticker_not_asked", s.errors.ticker_not_asked],
    ["too_many_open", s.errors.too_many_open],
    ["bad_split", en.security.errors.bad_split],
    ["not_a_fund", en.fund.errors.not_a_fund],
    ["surprise", en.data.errors.unknown],
  ])("words a refusal (%s)", async (code, text) => {
    failWith = code;
    await open();
    pick("split");
    type(en.security.splitDate, "2025-02-03");
    type(en.security.splitRatio, "10");
    type(s.linkLabel, PAGE);
    send();
    expect(await screen.findByRole("alert")).toHaveTextContent(text);
    fireEvent.click(screen.getByRole("button", { name: en.security.cancel }));
    expect(screen.queryByLabelText(s.linkLabel)).toBeNull();
  });

  it("says what became of each", async () => {
    const statuses = ["waiting", "accepted", "declined", "ended", "withdrawn"] as const;
    found = {
      ...(found as Suggestions),
      mine: statuses.map((status, id) =>
        mine({
          id,
          status,
          reason: "Why not",
          field: "price",
          suggested: fact("101", { day: "2025-02-03", unit: "agorot", currency: "ILS" }),
        }),
      ),
    };
    show();
    const rows = within(await screen.findByRole("list", { name: s.mine })).getAllByRole("listitem");
    expect(rows).toHaveLength(5);
    expect(screen.getAllByRole("button", { name: new RegExp(s.withdraw) })).toHaveLength(1);
    statuses.forEach((status, i) => {
      expect(rows[i]).toHaveTextContent(s.statuses[status]);
      expect(rows[i]).toHaveTextContent("101 agorot");
      expect(rows[i]).toHaveTextContent("Why not");
    });
  });

  it("takes back one that waits", async () => {
    found = { ...(found as Suggestions), mine: [mine({ id: 7 })] };
    show();
    const name = `${s.withdraw}: ${s.fields.fee}, 0.5%`;
    fireEvent.click(await screen.findByRole("button", { name }));
    expect(await screen.findByText(s.withdrawn)).toBeInTheDocument();
    expect(taken).toEqual(["/api/securities/5/suggestions/7"]);
    expect(screen.getByRole("list", { name: s.mine })).toHaveTextContent(s.statuses.withdrawn);
    expect(screen.queryByRole("button", { name })).toBeNull();
  });

  it("says when one was answered meanwhile, and shows the answer", async () => {
    found = { ...(found as Suggestions), mine: [mine()] };
    failWith = "suggestion_not_waiting";
    show();
    fireEvent.click(await screen.findByRole("button", { name: new RegExp(s.withdraw) }));
    expect(await screen.findByRole("alert")).toHaveTextContent(s.errors.suggestion_not_waiting);
    await waitFor(() => {
      expect(screen.getByRole("list", { name: s.mine })).toHaveTextContent(s.statuses.accepted);
    });
  });

  it("corrects one that waits, starting from what was sent", async () => {
    const price = fact("101", { day: "2025-02-03", unit: "major", currency: "ILS" });
    found = {
      ...(found as Suggestions),
      mine: [mine({ id: 7, field: "price", suggested: price, reason: "Why" })],
    };
    show();
    fireEvent.click(await screen.findByRole("button", { name: new RegExp(s.correct) }));
    expect(screen.queryByRole("button", { name: new RegExp(s.withdraw) })).toBeNull();
    expect(screen.getByText(new RegExp(s.correctNote))).toBeInTheDocument();
    type(s.fields.price, "102");
    failWith = "suggestion_not_waiting";
    send();
    expect(await screen.findByRole("alert")).toHaveTextContent(s.errors.suggestion_not_waiting);
    await waitFor(() => {
      expect(asked).toEqual(["GET", "POST", "GET"]);
    });
    failWith = null;
    send();
    expect(await screen.findByText(s.sent)).toBeInTheDocument();
    expect(sent[1]).toEqual({
      field: "price",
      value: "102",
      day: "2025-02-03",
      unit: "major",
      link: PAGE,
      reason: "Why",
      replaces: 7,
    });
  });

  it("shows an approved value's source to who may see it, and offers a viewer nothing", async () => {
    role = "view";
    const waiting = [mine()]; // sent while they could
    const links = [{ url: PAGE, domain: "fund.example.com" }];
    found = {
      ...(found as Suggestions),
      mine: waiting,
      approved: [
        { field: "fee", value: fact("0.5"), links },
        { field: "split", value: fact("10", { day: "2025-02-03" }), links: [] },
      ],
    };
    show();
    const link = await screen.findByRole("link", { name: "fund.example.com" });
    expect(link).toHaveAttribute("href", PAGE);
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
    expect(screen.getAllByRole("link")).toHaveLength(1);
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("offers nothing to the administrator, in the demo, or when it can't load", async () => {
    isAdmin = true;
    const first = show();
    await waitFor(() => {
      expect(asked).toEqual(["GET"]);
    });
    await waitFor(() => {
      expect(screen.queryByText(s.title)).toBeNull();
    });
    first.unmount();
    isAdmin = false;
    isDemo = true;
    const second = show();
    await new Promise((done) => setTimeout(done, 50));
    expect(asked).toEqual(["GET"]);
    second.unmount();
    isDemo = false;
    found = "fail";
    show();
    await new Promise((done) => setTimeout(done, 50));
    expect(screen.queryByText(s.title)).toBeNull();
  });
});

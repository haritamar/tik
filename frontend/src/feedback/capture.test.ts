import { afterEach, describe, expect, it } from "vitest";

import {
  currentParams,
  currentRoute,
  describe as describeElement,
  keyFor,
  labelOf,
  pathOf,
  pickableAt,
  pickableParent,
  pickables,
  roleOf,
  UI_MARK,
} from "./capture";

afterEach(() => {
  document.body.innerHTML = "";
  window.history.replaceState(null, "", "/");
});

function html(markup: string): HTMLElement {
  document.body.innerHTML = markup;
  return document.body;
}

describe("keyFor", () => {
  it("finds the one key that spells the text in this language", () => {
    expect(keyFor("Home", "en")).toBe("nav.home");
    expect(keyFor("  Home ", "en")).toBe("nav.home");
    expect(keyFor("סקירה", "he")).toBe("nav.home");
  });

  it("gives nothing for text no key spells, or with a placeholder", () => {
    expect(keyFor("Dana Levi", "en")).toBeUndefined();
    expect(keyFor("", "en")).toBeUndefined();
    expect(keyFor("{{count}} open questions", "en")).toBeUndefined();
  });

  it("gives nothing when many keys spell it, unless one is on the page shown", () => {
    expect(keyFor("Net worth", "en")).toBeUndefined();
    expect(keyFor("Net worth", "en", "home")).toBe("home.netWorth");
    expect(keyFor("Net worth", "en", "costs")).toBeUndefined();
  });
});

describe("pathOf", () => {
  it("joins the data-fb values from the outside in", () => {
    html('<div data-fb="page"><section data-fb="card"><p id="x">hi</p></section></div>');
    expect(pathOf(document.getElementById("x") as HTMLElement)).toBe("page > card");
  });

  it("is nothing without tags, with odd characters only, or with a long run of digits", () => {
    html('<div data-fb="a b!"><p id="x">hi</p></div><div data-fb="row-2024"><i id="y"></i></div>');
    expect(pathOf(document.getElementById("x") as HTMLElement)).toBe("ab");
    expect(pathOf(document.getElementById("y") as HTMLElement)).toBeUndefined();
    html('<p id="z"></p><b data-fb="!!" id="w"></b>');
    expect(pathOf(document.getElementById("z") as HTMLElement)).toBeUndefined();
    expect(pathOf(document.getElementById("w") as HTMLElement)).toBeUndefined();
  });

  it("is nothing when too long", () => {
    html(`<div data-fb="${"x".repeat(301)}" id="x"></div>`);
    expect(pathOf(document.getElementById("x") as HTMLElement)).toBeUndefined();
  });
});

describe("what is pickable", () => {
  it("lists tagged parts, charts, rows, messages, cards and sections, not the feedback UI", () => {
    html(`
      <section id="s"><svg role="img" id="chart"></svg><div role="alert" id="a"></div></section>
      <table><tbody><tr id="r"><td>x</td></tr></tbody></table>
      <div data-fb="thing" id="t"></div>
      <div ${UI_MARK} ><section id="mine"></section></div>
      <div aria-hidden="true"><section id="hidden"></section></div>
      <p id="plain"></p>`);
    expect(pickables().map((e) => e.id)).toEqual(["s", "chart", "a", "r", "t"]);
  });

  it("finds the nearest pickable ancestor and then the next one up", () => {
    html('<section id="outer"><div data-fb="x" id="mid"><span id="leaf">t</span></div></section>');
    const leaf = document.getElementById("leaf");
    expect(pickableAt(leaf)?.id).toBe("mid");
    expect(pickableParent(pickableAt(leaf) as HTMLElement)?.id).toBe("outer");
    expect(pickableParent(document.getElementById("outer") as HTMLElement)).toBeNull();
    expect(pickableAt(document.body)).toBeNull();
    expect(pickableAt(null)).toBeNull();
    expect(pickableAt(window)).toBeNull();
  });
});

describe("roles and labels", () => {
  it("uses an explicit role, then the tag's own, then the tag", () => {
    html(
      '<div role="alert" id="a"></div><nav id="n"></nav><table><tbody><tr id="r"></tr></tbody></table><i id="i"></i><div role="9x" id="b"></div>',
    );
    const el = (id: string) => document.getElementById(id) as HTMLElement;
    expect(roleOf(el("a"))).toBe("alert");
    expect(roleOf(el("n"))).toBe("navigation");
    expect(roleOf(el("r"))).toBe("row");
    expect(roleOf(el("i"))).toBe("i");
    expect(roleOf(el("b"))).toBe("element");
  });

  it("takes the name from aria-label, aria-labelledby or a heading", () => {
    html(`<section aria-label=" Own  name " id="a"></section>
      <section aria-labelledby="h1 gone" id="b"></section><h2 id="h1">Named by</h2>
      <section id="c"><h3>Heading</h3></section><section id="d"></section>
      <section aria-labelledby="gone" id="e"></section>`);
    const el = (id: string) => document.getElementById(id) as HTMLElement;
    expect(labelOf(el("a"))).toBe("Own name");
    expect(labelOf(el("b"))).toBe("Named by");
    expect(labelOf(el("c"))).toBe("Heading");
    expect(labelOf(el("d"))).toBe("");
    expect(labelOf(el("e"))).toBe("");
  });
});

describe("describe", () => {
  it("masks label and text and adds the key and path, nothing of the screen's own words", () => {
    html(`<div data-fb="page"><section aria-label="Home" id="x">
      Wealth of Dana Levi, account 12-345678: 1,234.56 on 03/11/2024
    </section></div>`);
    const picked = describeElement(document.getElementById("x") as HTMLElement, "en");
    expect(picked).toMatchObject({ role: "region", label: "Home", key: "nav.home", path: "page" });
    expect(picked.text).toBe("‹28› 99-999999: 9,999.99 ‹2› DD/MM/YYYY");
    expect(JSON.stringify(picked)).not.toMatch(/Dana|Levi|345678|1,234|2024/);
  });

  it("leaves out what is empty and keeps each field within the server's limit", () => {
    html(`<section id="x">${"word ".repeat(600)}</section>`);
    const picked = describeElement(document.getElementById("x") as HTMLElement, "en");
    expect(picked).toEqual({ role: "region", text: expect.any(String) as string });
    expect((picked.text ?? "").length).toBeLessThanOrEqual(1000);
    html('<section id="y"></section>');
    expect(describeElement(document.getElementById("y") as HTMLElement, "en")).toEqual({
      role: "region",
    });
  });
});

describe("the page's route and params", () => {
  it("reads the hash route, and the params the page keeps", () => {
    window.history.replaceState(
      null,
      "",
      "/?range=3y&q=dana&scope=retirement&from=" + "x".repeat(250) + "#/returns?x=1",
    );
    expect(currentRoute()).toBe("/returns");
    expect(currentParams("/returns")).toEqual({ scope: "retirement" });
    expect(currentParams("/")).toEqual({ range: "3y" });
    expect(currentParams("/data")).toEqual({});
  });

  it("falls back to the root for a route the server would refuse", () => {
    window.history.replaceState(null, "", "/#/a b");
    expect(currentRoute()).toBe("/");
    window.history.replaceState(null, "", "/#/");
    expect(currentRoute()).toBe("/");
  });
});

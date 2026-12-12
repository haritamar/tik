import { describe, expect, it } from "vitest";

import { cssVariablesResolver, theme, token, tokens } from "./theme";

describe("theme tokens", () => {
  it("define every token in both themes", () => {
    expect(Object.keys(tokens.dark).sort()).toEqual(Object.keys(tokens.light).sort());
  });

  it("are exposed as CSS variables per scheme, with the page background", () => {
    const vars = cssVariablesResolver(theme as never);
    expect(vars.light["--tik-card"]).toBe(tokens.light.card);
    expect(vars.dark["--tik-card"]).toBe(tokens.dark.card);
    expect(vars.dark["--mantine-color-body"]).toBe(tokens.dark.bg);
  });

  it("are referenced by name", () => {
    expect(token("accent-soft")).toBe("var(--tik-accent-soft)");
  });
});

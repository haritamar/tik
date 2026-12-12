import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

import { tokens } from "./theme/theme";

const root = join(__dirname, "..");
const publicDir = join(root, "public");

interface ManifestIcon {
  src: string;
  sizes: string;
  purpose: string;
}

const manifest = JSON.parse(readFileSync(join(publicDir, "manifest.json"), "utf8")) as {
  display: string;
  start_url: string;
  background_color: string;
  theme_color: string;
  icons: ManifestIcon[];
};

describe("web app manifest", () => {
  it("is installable: standalone, with 192 and 512 icons and a maskable one", () => {
    expect(manifest.display).toBe("standalone");
    expect(manifest.start_url).toBe("/");
    const sizes = manifest.icons.filter((i) => i.purpose === "any").map((i) => i.sizes);
    expect(sizes).toEqual(expect.arrayContaining(["192x192", "512x512"]));
    expect(manifest.icons.some((i) => i.purpose === "maskable")).toBe(true);
  });

  it("points at icon files that exist", () => {
    for (const icon of manifest.icons) {
      expect(existsSync(join(publicDir, icon.src))).toBe(true);
    }
    const html = readFileSync(join(root, "index.html"), "utf8");
    for (const [, href] of html.matchAll(
      /<link rel="(?:icon|apple-touch-icon|manifest)" href="([^"]+)"/g,
    )) {
      expect(existsSync(join(publicDir, href ?? ""))).toBe(true);
    }
  });

  it("keeps its colors in step with the theme tokens", () => {
    expect(manifest.background_color).toBe(tokens.light.bg);
    expect(manifest.theme_color).toBe(tokens.light.card);
    const html = readFileSync(join(root, "index.html"), "utf8");
    expect(html).toContain(`content="${tokens.light.card}" media="(prefers-color-scheme: light)"`);
    expect(html).toContain(`content="${tokens.dark.card}" media="(prefers-color-scheme: dark)"`);
  });
});

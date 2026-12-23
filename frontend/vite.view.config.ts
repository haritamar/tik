import { basename, resolve } from "node:path";

import react from "@vitejs/plugin-react";
import { defineConfig, type Plugin } from "vite";

// The view of staged rows inside an assistant's chat (docs/plan/21-connector-for-ai-assistants.md):
// one HTML file with everything in it, as the assistant shows it in a frame that may load nothing.
// Built after the app, into its folder; the connector serves it (backend/src/tik/connector/view.py).

/** The texts the view uses; the rest of the app's would be most of the file. */
const TEXTS = [
  "connector.preview",
  "data.added",
  "data.propertyItems",
  "data.types",
  "data.errors.unknown",
  "notes",
];

function onlyItsTexts(): Plugin {
  type Tree = { [key: string]: Tree | string };
  return {
    name: "tik-view-texts",
    enforce: "pre",
    transform(code, id) {
      if (!/\/src\/i18n\/(he|en)\.json$/.test(id)) return null;
      const all = JSON.parse(code) as Tree;
      const kept: Tree = {};
      for (const path of TEXTS) {
        const keys = path.split(".");
        const last = keys.pop() ?? "";
        let from = all;
        let to = kept;
        for (const key of keys) {
          from = from[key] as Tree;
          to = (to[key] ??= {}) as Tree;
        }
        const found = from[last];
        if (found === undefined) throw new Error(`no text ${path} in ${id}`);
        to[last] = found;
      }
      return { code: JSON.stringify(kept), map: null };
    },
  };
}

/** Puts the script and the styles into the page, and the page where the connector looks for it. */
function oneFile(): Plugin {
  return {
    name: "tik-view-one-file",
    enforce: "post",
    generateBundle(_, bundle) {
      const files = Object.values(bundle);
      const page = files.find((f) => f.type === "asset" && f.fileName.endsWith(".html"));
      const scripts = files.filter((f) => f.type === "chunk");
      const [script] = scripts;
      if (page?.type !== "asset" || script === undefined || scripts.length !== 1)
        throw new Error("the view must be one page with one script");
      const styles = files.flatMap((f) =>
        f.type === "asset" && f.fileName.endsWith(".css") ? [String(f.source)] : [],
      );
      const html = String(page.source)
        .replace(/<script\b[^>]*><\/script>\s*/g, "")
        .replace(/<link\b[^>]*rel="stylesheet"[^>]*>\s*/g, "");
      // Functions: "$&" in the code would mean something in a replacement string.
      page.source = html
        .replace("</head>", () => `<style>${styles.join("\n")}</style></head>`)
        .replace(
          "</body>",
          () =>
            `<script type="module">${script.code.replace(/<\/(script)/gi, "<\\/$1")}</script></body>`,
        );
      page.fileName = `connector/${basename(page.fileName)}`;
      for (const [key, file] of Object.entries(bundle))
        if (file !== page) Reflect.deleteProperty(bundle, key);
    },
  };
}

export default defineConfig({
  plugins: [onlyItsTexts(), react(), oneFile()],
  publicDir: false,
  build: {
    emptyOutDir: false,
    cssCodeSplit: false,
    modulePreload: false,
    assetsInlineLimit: Number.MAX_SAFE_INTEGER,
    rolldownOptions: {
      input: resolve(import.meta.dirname, "src/connector/view/staged-rows.html"),
      output: { codeSplitting: false },
    },
  },
});

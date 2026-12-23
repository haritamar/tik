import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

import { origin, PORTS } from "./ports";

export default defineConfig({
  plugins: [react()],
  build: {
    rolldownOptions: {
      output: {
        // The libraries every page shares, apart from the app's code, so the main chunk stays
        // small and a change to the app doesn't invalidate them.
        codeSplitting: {
          groups: [
            { name: "react", test: /node_modules[\\/](react|react-dom|scheduler)[\\/]/ },
            { name: "mantine", test: /node_modules[\\/]@mantine[\\/]/ },
          ],
        },
      },
    },
  },
  server: {
    port: PORTS.vite,
    strictPort: true,
    // Other local pages may not read the dev server's answers (old#633).
    cors: false,
    // The object form keeps the browser's Host (only the string form defaults `changeOrigin` on):
    // the API (local mode) takes a page's Origin only if it equals the request's Host.
    proxy: { "/api": { target: origin(PORTS.api) } },
  },
  test: {
    globals: true,
    environment: "jsdom",
    setupFiles: ["src/setupTests.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
    // Room for a few slow waits (`asyncUtilTimeout` in setupTests.ts); the default is 5 seconds.
    testTimeout: 20_000,
    coverage: {
      provider: "v8",
      include: ["src/**/*.{ts,tsx}"],
      exclude: [
        "src/main.tsx",
        "src/connector/view/main.tsx",
        "src/api/schema.d.ts",
        "src/**/*.test.{ts,tsx}",
        "src/setupTests.ts",
      ],
      thresholds: { lines: 80, functions: 80, branches: 80, statements: 80 },
    },
  },
});

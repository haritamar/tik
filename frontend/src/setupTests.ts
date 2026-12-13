import "@testing-library/jest-dom/vitest";

import { Blob as NodeBlob, File as NodeFile } from "node:buffer";

import { cleanup, configure } from "@testing-library/react";
import { afterEach, vi } from "vitest";

// Request and Response are Node's, which builds and reads a multipart body with the global File
// (since Node 26): jsdom's File there loses the content and fails the parse (old#378). So the tests
// use Node's File, Blob and FormData too. Node exports no FormData, and jsdom has replaced the
// global one by now: take it from a parsed body. Defined, not assigned: Vitest passes an assignment
// on to jsdom's window, and its Request would then take Node's classes for jsdom's.
const nodeForm = await new Response(new URLSearchParams()).formData();
for (const [name, value] of Object.entries({
  Blob: NodeBlob,
  File: NodeFile,
  FormData: nodeForm.constructor,
})) {
  Object.defineProperty(globalThis, name, { value, configurable: true, writable: true });
}

// `findBy...` and `waitFor` wait this long, not their default of one second: a file's first visit to
// a page loads its code (`lazy` in App.tsx), which takes longer on a busy machine. They return as
// soon as the element is there, so only a failing test is slower. Keep it well below `testTimeout`
// (vite.config.ts): then the failure names the element that is missing.
configure({ asyncUtilTimeout: 5000 });

// jsdom has neither: Mantine needs them. `phoneWidth` switches the phone media query,
// `standalone` the installed app's.
export const media = { phoneWidth: false, standalone: false };

Object.defineProperty(window, "matchMedia", {
  writable: true,
  value: (query: string) => ({
    matches: query.includes("max-width: 719.98px")
      ? media.phoneWidth
      : query === "(display-mode: standalone)" && media.standalone,
    media: query,
    onchange: null,
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    addListener: vi.fn(),
    removeListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }),
});

class ResizeObserverStub {
  observe() {}
  unobserve() {}
  disconnect() {}
}
window.ResizeObserver = ResizeObserverStub;

afterEach(() => {
  cleanup();
  media.phoneWidth = false;
  media.standalone = false;
  window.localStorage.clear();
  document.documentElement.lang = "he";
  document.documentElement.dir = "rtl";
});

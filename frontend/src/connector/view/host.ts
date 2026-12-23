import { type Language } from "../../i18n";
import { isAnswer, type RowsAnswer } from "./answer";

// The view's side of MCP Apps (docs/plan/21-connector-for-ai-assistants.md, "The view of staged
// rows"): JSON-RPC messages with the page that holds the frame, the assistant. The view asks it for
// two things only, to say hello and to open a link: never to call a tool.

const PROTOCOL = "2026-01-26";

export interface ViewState {
  /** The assistant's, until the answer names the person's own. */
  language: Language;
  theme: "light" | "dark";
  phase: "sending" | "answered" | "refused" | "stopped";
  answer: RowsAnswer | null;
}

export interface Host {
  state: () => ViewState;
  subscribe: (listener: () => void) => () => void;
  /** Whether the assistant opened the address. */
  open: (url: string) => Promise<boolean>;
  close: () => void;
}

type Fields = Record<string, unknown>;

function fields(value: unknown): Fields {
  return typeof value === "object" && value !== null ? (value as Fields) : {};
}

function languageOf(locale: unknown): Language {
  return typeof locale === "string" && /^(he|iw)\b/i.test(locale) ? "he" : "en";
}

export function connect(own: Window, version: string): Host {
  const holder = own.parent;
  let state: ViewState = {
    language: languageOf(own.navigator.language),
    theme: own.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light",
    phase: "sending",
    answer: null,
  };
  const listeners = new Set<() => void>();
  const waiting = new Map<number, (message: Fields) => void>();
  let last = 0;

  const set = (next: Partial<ViewState>) => {
    state = { ...state, ...next };
    listeners.forEach((listener) => {
      listener();
    });
  };
  const send = (message: Fields) => {
    // The assistant's address isn't known; nothing said here is secret from it.
    holder.postMessage({ jsonrpc: "2.0", ...message }, "*");
  };
  const ask = (method: string, params: Fields) =>
    new Promise<Fields>((resolve) => {
      last += 1;
      waiting.set(last, resolve);
      send({ id: last, method, params });
    });
  const look = (context: Fields) => {
    set({
      ...(context.theme === "light" || context.theme === "dark" ? { theme: context.theme } : {}),
      ...(typeof context.locale === "string" ? { language: languageOf(context.locale) } : {}),
    });
  };

  const received = (event: MessageEvent<unknown>) => {
    const message = fields(event.data);
    if (event.source !== holder || message.jsonrpc !== "2.0") return;
    const params = fields(message.params);
    if (typeof message.method !== "string") {
      const answered = typeof message.id === "number" ? waiting.get(message.id) : undefined;
      if (typeof message.id === "number") waiting.delete(message.id);
      answered?.(message);
      return;
    }
    switch (message.method) {
      case "ui/notifications/tool-result":
        if (params.isError === true) set({ phase: "refused", answer: null });
        else if (isAnswer(params)) set({ phase: "answered", answer: params });
        else set({ phase: "stopped", answer: null }); // nothing this page can read
        break;
      case "ui/notifications/tool-cancelled":
        if (state.phase === "sending") set({ phase: "stopped" });
        break;
      case "ui/notifications/host-context-changed":
        look(params);
        break;
      default:
        // A request waits for an answer: one before the frame closes, or a check that it is there.
        if (message.id === undefined) break;
        if (message.method === "ui/resource-teardown" || message.method === "ping")
          send({ id: message.id, result: {} });
        else send({ id: message.id, error: { code: -32601, message: "Method not found" } });
    }
  };
  own.addEventListener("message", received);

  // The frame is as tall as what it shows.
  const measured = new ResizeObserver(() => {
    const { width, height } = own.document.documentElement.getBoundingClientRect();
    send({
      method: "ui/notifications/size-changed",
      params: { width: Math.ceil(width), height: Math.ceil(height) },
    });
  });

  void ask("ui/initialize", {
    appInfo: { name: "tik", version },
    appCapabilities: { availableDisplayModes: ["inline"] },
    protocolVersion: PROTOCOL,
  }).then((message) => {
    if (message.error !== undefined) return;
    look(fields(fields(message.result).hostContext));
    send({ method: "ui/notifications/initialized" });
    measured.observe(own.document.documentElement);
  });

  return {
    state: () => state,
    subscribe: (listener) => {
      listeners.add(listener);
      return () => {
        listeners.delete(listener);
      };
    },
    open: async (url) => {
      const message = await ask("ui/open-link", { url });
      return message.error === undefined && fields(message.result).isError !== true;
    },
    close: () => {
      own.removeEventListener("message", received);
      measured.disconnect();
    },
  };
}

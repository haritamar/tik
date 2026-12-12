import { MantineProvider } from "@mantine/core";
import { QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { useTranslation } from "react-i18next";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createQueryClient } from "../app/Providers";
import { rememberLanguage } from ".";
import { useLanguage } from "./LanguageProvider";
import { type Me, ME_KEY, UserLanguageProvider } from "./UserLanguageProvider";

const ME: Me = {
  id: 1,
  email: "local@tik.invalid",
  name: "local",
  locale: "en",
  is_local: true,
  is_admin: true,
};

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

const patches: unknown[] = [];
let release = () => {};

function serve(patch: "ok" | "fail") {
  let me = ME;
  // The save answers only when released, so a test can look before it does.
  const answered = new Promise<void>((resolve) => {
    release = resolve;
  });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (request: Request) => {
      if (request.method === "PATCH") {
        const body = (await request.json()) as { locale: "he" | "en" };
        patches.push(body);
        await answered;
        if (patch === "fail") return json({ code: "read_only", message: "x", details: {} }, 409);
        me = { ...me, ...body };
        return json(me);
      }
      return json(me);
    }),
  );
}

function Probe() {
  const { t } = useTranslation();
  const { language, setLanguage } = useLanguage();
  return (
    <button
      type="button"
      onClick={() => {
        setLanguage(language === "he" ? "en" : "he");
      }}
    >
      {t("nav.home")}
    </button>
  );
}

function renderProvider() {
  const client = createQueryClient();
  client.setDefaultOptions({ queries: { retry: false }, mutations: { retry: false } });
  render(
    <QueryClientProvider client={client}>
      <MantineProvider env="test">
        <UserLanguageProvider>
          <Probe />
        </UserLanguageProvider>
      </MantineProvider>
    </QueryClientProvider>,
  );
  return client;
}

afterEach(() => {
  vi.unstubAllGlobals();
  patches.length = 0;
});

describe("UserLanguageProvider", () => {
  it("uses the user's language over the browser's, and remembers it", async () => {
    rememberLanguage("he");
    serve("ok");
    release();
    renderProvider();
    expect(screen.getByRole("button", { name: "סקירה" })).toBeInTheDocument(); // before /me
    expect(await screen.findByRole("button", { name: "Home" })).toBeInTheDocument();
    expect(document.documentElement.dir).toBe("ltr");
    expect(window.localStorage.getItem("tik-language")).toBe("en");
  });

  it("saves a change through PATCH /me and shows it at once", async () => {
    serve("ok");
    const client = renderProvider();
    fireEvent.click(await screen.findByRole("button", { name: "Home" }));
    expect(await screen.findByRole("button", { name: "סקירה" })).toBeInTheDocument();
    await waitFor(() => {
      expect(patches).toEqual([{ locale: "he" }]);
    });
    release(); // shown before the server answered
    await waitFor(() => {
      expect(client.getQueryData<Me>(ME_KEY)?.locale).toBe("he");
    });
    expect(document.documentElement.dir).toBe("rtl");
  });

  it("puts the language back when the save fails", async () => {
    serve("fail");
    renderProvider();
    fireEvent.click(await screen.findByRole("button", { name: "Home" }));
    expect(await screen.findByRole("button", { name: "סקירה" })).toBeInTheDocument();
    await waitFor(() => {
      expect(patches).toHaveLength(1);
    });
    release();
    expect(await screen.findByRole("button", { name: "Home" })).toBeInTheDocument();
  });
});

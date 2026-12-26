import { fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { App } from "../App";
import en from "../i18n/en.json";
import he from "../i18n/he.json";
import { fakeApi, renderWithProviders, requests } from "../testing/fakeApi";
import { PrivacyPage } from "./PrivacyPage";
import { resetSignedOut } from "./signedOut";
import { returnTarget, SignInPage } from "./SignInPage";

// The sign-in page, the 401 handling, sign-out and the privacy page (invented values).

const SIGNED_OUT = new Response(
  JSON.stringify({ code: "signed_out", message: "sign in first", details: {} }),
  { status: 401, headers: { "Content-Type": "application/json" } },
);

function signedOut() {
  return SIGNED_OUT.clone();
}

function hostedMe(over: Record<string, unknown> = {}) {
  return {
    id: 2,
    email: "noa@example.com",
    name: "Noa",
    locale: "en",
    is_local: false,
    is_admin: false,
    ...over,
  };
}

function at(url: string) {
  window.history.replaceState(null, "", url);
}

describe("auth", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem("tik-language", "en");
    at("/");
  });
  afterEach(() => {
    resetSignedOut();
    vi.unstubAllGlobals();
    at("/");
  });

  describe("the sign-in page", () => {
    it("has one button to the provider, that comes back to the page the user was on", () => {
      at("/?range=1y#/returns");
      renderWithProviders(<SignInPage />);
      const button = screen.getByRole("link", { name: en.signin.button });
      expect(button).toHaveAttribute(
        "href",
        `/api/auth/login?next=${encodeURIComponent("/?range=1y#/returns")}`,
      );
      expect(screen.getByRole("link", { name: en.signin.privacy })).toHaveAttribute(
        "href",
        "/#/privacy",
      );
      expect(screen.getByText(en.signin.title)).toBeInTheDocument();
      expect(screen.queryByRole("alert")).toBeNull();
    });

    it.each([
      ["en", en],
      ["he", he],
    ] as const)("names the provider once it is known, in %s", async (language, words) => {
      window.localStorage.setItem("tik-language", language);
      fakeApi({ "/api/auth/provider": { name: "Home id" } });
      at("/?error=not_invited#/signin");
      renderWithProviders(<SignInPage />);
      const named = (text: string) => text.replaceAll("{{provider}}", "Home id");
      expect(
        await screen.findByRole("link", { name: named(words.signin.button_named) }),
      ).toBeInTheDocument();
      expect(screen.getByText(named(words.signin.intro_named))).toBeInTheDocument();
      expect(screen.getByRole("alert")).toHaveTextContent(
        named(words.signin.errors.not_invited_named),
      );
    });

    it("names no provider when the operator gave none", async () => {
      fakeApi({ "/api/auth/provider": { name: null } });
      renderWithProviders(<SignInPage />);
      await waitFor(() => {
        expect(requests.map((u) => u.pathname)).toContain("/api/auth/provider");
      });
      expect(screen.getByRole("link", { name: en.signin.button })).toHaveTextContent("Sign in");
      expect(document.body).not.toHaveTextContent(/Google|\{\{/);
    });

    it("never comes back to the sign-in page itself", () => {
      expect(returnTarget({ pathname: "/", search: "?error=not_invited", hash: "#/signin" })).toBe(
        "/",
      );
      expect(returnTarget({ pathname: "/", search: "", hash: "#/costs" })).toBe("/#/costs");
    });

    it.each(["not_invited", "account_mismatch", "email_not_verified", "sign_in_failed"] as const)(
      "says what %s means",
      (code) => {
        at(`/?error=${code}#/signin`);
        renderWithProviders(<SignInPage />);
        expect(screen.getByRole("alert")).toHaveTextContent(en.signin.errors[code]);
      },
    );

    it("tells an invited person who waits for approval so, and checks again by signing in", () => {
      at("/?error=waiting_approval#/signin");
      renderWithProviders(<SignInPage />);
      const w = en.signin.waiting;
      expect(screen.getByRole("heading", { name: w.title })).toBeInTheDocument();
      expect(screen.getByText(w.body)).toBeInTheDocument();
      expect(screen.getByRole("link", { name: w.check })).toHaveAttribute(
        "href",
        "/api/auth/login?next=%2F",
      );
      expect(screen.queryByRole("alert")).toBeNull();
      expect(screen.queryByRole("link", { name: en.signin.button })).toBeNull();
    });

    it("words a code it doesn't know as a failed sign-in", () => {
      at("/?error=surprise#/signin");
      renderWithProviders(<SignInPage />);
      expect(screen.getByRole("alert")).toHaveTextContent(en.signin.errors.sign_in_failed);
    });

    it("reads in Hebrew, right to left, when that is the language", async () => {
      window.localStorage.setItem("tik-language", "he");
      renderWithProviders(<SignInPage />);
      expect(await screen.findByRole("link", { name: he.signin.button })).toBeInTheDocument();
      expect(document.documentElement.dir).toBe("rtl");
    });
  });

  describe("a signed-out answer", () => {
    it("shows the sign-in page instead of the app", async () => {
      fakeApi({ "/api/me": signedOut, "/api/portfolios": signedOut });
      renderWithProviders(<App />);
      expect(await screen.findByRole("link", { name: en.signin.button })).toBeInTheDocument();
    });

    it("shows the sign-in page at /signin even before any request fails", () => {
      fakeApi({ "/api/me": hostedMe() });
      at("/#/signin");
      window.location.hash = "#/signin";
      renderWithProviders(<App />);
      expect(screen.getByRole("link", { name: en.signin.button })).toBeInTheDocument();
    });

    it("leaves the privacy page public", async () => {
      fakeApi({ "/api/me": signedOut });
      window.location.hash = "#/privacy";
      renderWithProviders(<App />);
      expect(await screen.findByRole("heading", { name: en.privacy.title })).toBeInTheDocument();
      await waitFor(() => {
        expect(requests.some((u) => u.pathname === "/api/me")).toBe(true);
      });
      expect(screen.queryByRole("link", { name: en.signin.button })).toBeNull();
      window.location.hash = "";
    });
  });

  describe("signing out", () => {
    it("is in the account menu with the signed-in email, and ends the session", async () => {
      const assign = vi.fn();
      vi.stubGlobal("location", { assign, hash: "", search: "", pathname: "/" });
      fakeApi({
        "/api/me": hostedMe(),
        "/api/portfolios": [],
        "/api/auth/logout": new Response(null, { status: 204 }),
      });
      renderWithProviders(<App />);
      fireEvent.click(await screen.findByRole("button", { name: en.header.account }));
      expect(await screen.findByText("Signed in as noa@example.com")).toBeInTheDocument();
      expect(screen.getByRole("menuitem", { name: en.header.privacy })).toHaveAttribute(
        "href",
        "#/privacy",
      );
      fireEvent.click(screen.getByRole("menuitem", { name: en.header.signOut }));
      await waitFor(() => {
        expect(assign).toHaveBeenCalledWith("/");
      });
      expect(requests.some((u) => u.pathname === "/api/auth/logout")).toBe(true);
    });

    it("isn't offered to the local user, who has no sign-in", async () => {
      fakeApi({
        "/api/me": hostedMe({ email: "local@tik.invalid", is_local: true, is_admin: true }),
        "/api/portfolios": [],
      });
      renderWithProviders(<App />);
      await screen.findByRole("link", { name: en.nav.settings });
      expect(screen.queryByRole("button", { name: en.header.account })).toBeNull();
    });
  });

  describe("the privacy page", () => {
    it.each([
      ["en", en],
      ["he", he],
    ] as const)("says what is kept and who can see it, in %s", async (language, words) => {
      window.localStorage.setItem("tik-language", language);
      renderWithProviders(<PrivacyPage />);
      expect(await screen.findByRole("heading", { name: words.privacy.title })).toBeInTheDocument();
      for (const id of ["signin", "data", "sharing", "operator", "delete"] as const) {
        expect(screen.getByText(words.privacy.sections[id].body)).toBeInTheDocument();
      }
      expect(screen.getByText(words.privacy.sections.data.stored)).toBeInTheDocument();
      expect(screen.getByText(words.privacy.sections.sharing.address)).toBeInTheDocument();
      const securities = screen.getByText(words.privacy.sections.sharing.securities);
      for (const service of ["Yahoo Finance", "Funder", "OpenFIGI"]) {
        expect(securities).toHaveTextContent(service);
      }
      expect(securities).toHaveTextContent(
        language === "he" ? "משרד האוצר האמריקאי" : "US Treasury",
      );
      expect(screen.getByText(words.privacy.sections.sharing.assistant)).toBeInTheDocument();
    });

    it("names the provider people sign in with", async () => {
      fakeApi({ "/api/auth/provider": { name: "Home id" } });
      renderWithProviders(<PrivacyPage />);
      const text = en.privacy.sections.signin.body_named.replaceAll("{{provider}}", "Home id");
      expect(await screen.findByText(text)).toBeInTheDocument();
    });

    it.each([
      ["en", { en: "Kept in Utopia.", he: "נשמר באוטופיה." }, "Kept in Utopia."],
      ["he", { en: "Kept in Utopia.", he: "נשמר באוטופיה." }, "נשמר באוטופיה."],
      ["en", { en: null, he: "נשמר באוטופיה." }, "נשמר באוטופיה."],
      ["he", { en: "Kept in Utopia.", he: null }, "Kept in Utopia."],
      ["en", { en: "Kept <b>here</b>.", he: null }, "Kept <b>here</b>."],
    ] as const)(
      "shows where the operator says the data is, in %s: %o",
      async (language, note, shown) => {
        window.localStorage.setItem("tik-language", language);
        fakeApi({ "/api/hosting-note": note });
        renderWithProviders(<PrivacyPage />);
        const words = language === "he" ? he : en;
        const text = await screen.findByText(shown);
        expect(text.previousElementSibling).toHaveTextContent(words.privacy.sections.data.stored);
        expect(text.nextElementSibling).toHaveTextContent(words.privacy.sections.data.body);
      },
    );

    it("shows only its own text when the operator says nothing", async () => {
      fakeApi({ "/api/hosting-note": { en: null, he: null } });
      renderWithProviders(<PrivacyPage />);
      await waitFor(() => {
        expect(requests.map((u) => u.pathname)).toContain("/api/hosting-note");
      });
      const stored = screen.getByText(en.privacy.sections.data.stored);
      expect(stored.nextElementSibling).toHaveTextContent(en.privacy.sections.data.body);
    });
  });
});

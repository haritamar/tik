import { MantineProvider } from "@mantine/core";
import { render, screen } from "@testing-library/react";
import { useTranslation } from "react-i18next";
import { describe, expect, it } from "vitest";

import { rememberLanguage } from ".";
import { LanguageProvider, useLanguage } from "./LanguageProvider";

function Probe() {
  const { t } = useTranslation();
  const { language } = useLanguage();
  return <span data-language={language}>{t("nav.home")}</span>;
}

describe("LanguageProvider", () => {
  it("lets the user's own locale win over the browser's choice", () => {
    rememberLanguage("he");
    render(
      <MantineProvider env="test">
        <LanguageProvider userLanguage="en">
          <Probe />
        </LanguageProvider>
      </MantineProvider>,
    );
    expect(screen.getByText("Home")).toHaveAttribute("data-language", "en");
    expect(document.documentElement.dir).toBe("ltr");
  });

  it("must be inside its provider", () => {
    expect(() => render(<Probe />)).toThrow("useLanguage outside LanguageProvider");
  });
});

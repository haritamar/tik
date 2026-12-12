import { Box, Stack, Text, UnstyledButton } from "@mantine/core";
import { useId, useState } from "react";
import { useTranslation } from "react-i18next";

import { ActionButton, Note } from "../pages/dataPage/ui";
import { useMyInvitations } from "../portfolio/Invitations";
import { usePortfolio } from "../portfolio/PortfolioProvider";
import { token } from "../theme/theme";
import { Icon } from "./icons";
import { dismissInstall, type Phone, useInstall, useInstallablePhone } from "./install";

/** How to add tik to this phone's home screen: the browser's own button, or the steps. */
export function InstallSteps({ phone }: { phone: Phone }) {
  const { t } = useTranslation();
  const { install, installed } = useInstall();
  if (installed) {
    return (
      <Note tone="gain" role="status">
        {t("install.installed")}
      </Note>
    );
  }
  if (install) {
    return (
      <ActionButton primary onClick={install} style={{ alignSelf: "flex-start" }}>
        {t("install.button")}
      </ActionButton>
    );
  }
  return (
    <Stack gap={8}>
      <ol style={{ margin: 0, paddingInlineStart: 20, fontSize: 15, lineHeight: 1.7 }}>
        {phone === "iphone" ? (
          <>
            <li>
              {t("install.iphone.share")}{" "}
              <span style={{ display: "inline-flex", verticalAlign: "middle" }}>
                <Icon name="share" size={20} />
              </span>
            </li>
            <li>{t("install.iphone.add")}</li>
          </>
        ) : (
          <>
            <li>{t("install.android.menu")}</li>
            <li>{t("install.android.add")}</li>
          </>
        )}
      </ol>
      {phone === "iphone" && (
        <Text fz={13} c={token("muted")}>
          {t("install.iphone.signIn")}
        </Text>
      )}
    </Stack>
  );
}

/**
 * Suggests adding tik to the home screen, above the page, until it is put away. Not before there
 * is a portfolio to look at, nor while an invitation waits for an answer (or may: not loaded yet).
 */
export function InstallBanner() {
  const { t } = useTranslation();
  const phone = useInstallablePhone();
  const { dismissed } = useInstall();
  const { current } = usePortfolio();
  const invitations = useMyInvitations().data;
  const [open, setOpen] = useState(false);
  const stepsId = useId();
  if (phone === null || dismissed || current === null || invitations?.length !== 0) return null;
  const button = { minHeight: 44, padding: "0 5px", fontSize: 13, whiteSpace: "nowrap" } as const;
  return (
    <Box
      component="section"
      data-fb="install-banner"
      aria-label={t("install.title")}
      mb={12}
      style={{
        background: token("accent-soft"),
        color: token("accent-text"),
        borderRadius: 12,
        padding: "0 10px",
      }}
    >
      <Box style={{ display: "flex", flexWrap: "wrap", alignItems: "center", columnGap: 2 }}>
        <span style={{ flex: "1 1 auto", fontSize: 13, fontWeight: 600 }}>
          {t("install.title")}
        </span>
        <UnstyledButton
          aria-expanded={open}
          aria-controls={open ? stepsId : undefined}
          onClick={() => {
            setOpen(!open);
          }}
          style={{ ...button, textDecoration: "underline" }}
        >
          {t("install.how")}
        </UnstyledButton>
        <UnstyledButton onClick={dismissInstall} style={button}>
          {t("install.notNow")}
        </UnstyledButton>
      </Box>
      {open && (
        <Stack id={stepsId} gap={8} pb={12} style={{ color: token("text") }}>
          <InstallSteps phone={phone} />
        </Stack>
      )}
    </Box>
  );
}

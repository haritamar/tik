import { Box, Stack, Text, Title } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { api, unwrap } from "../api/client";
import { LanguageToggle } from "../shell/controls";
import { token } from "../theme/theme";
import { useProviderWording } from "./provider";

const SECTIONS = ["signin", "data", "sharing", "operator", "delete"] as const;

/** The privacy page: public (no sign-in) and short. The provider's consent screen links to /privacy. */
export function PrivacyPage() {
  const { t, i18n } = useTranslation();
  const provider = useProviderWording();
  const { data: note } = useQuery({
    queryKey: ["hosting-note"],
    queryFn: async () => unwrap(await api.GET("/api/hosting-note")),
    staleTime: Infinity,
  });
  // The operator's own words about where the data is kept: plain text, in the language there is.
  const hosting = i18n.language === "he" ? (note?.he ?? note?.en) : (note?.en ?? note?.he);
  return (
    <Box component="main" mih="100vh" style={{ padding: 16 }}>
      <Stack gap={20} maw={640} mx="auto" py={24}>
        <Box style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
          <a
            href="/#/"
            style={{ color: token("accent-text"), textDecoration: "none", fontSize: 15 }}
          >
            {t("privacy.back")}
          </a>
          <LanguageToggle />
        </Box>
        <Title order={1} fz={28}>
          {t("privacy.title")}
        </Title>
        <Text>{t("privacy.intro")}</Text>
        {SECTIONS.map((id) => (
          <Stack key={id} gap={6} component="section">
            <Title order={2} fz={18}>
              {t(`privacy.sections.${id}.title`)}
            </Title>
            {id === "data" && (
              <>
                <Text>{t("privacy.sections.data.stored")}</Text>
                {hosting && <Text dir="auto">{hosting}</Text>}
              </>
            )}
            <Text>{t(`privacy.sections.${id}.body`, provider)}</Text>
            {id === "sharing" && <Text>{t("privacy.sections.sharing.address")}</Text>}
            {id === "sharing" && <Text>{t("privacy.sections.sharing.securities")}</Text>}
            {id === "sharing" && <Text>{t("privacy.sections.sharing.assistant")}</Text>}
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}

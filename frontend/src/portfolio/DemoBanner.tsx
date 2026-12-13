import { Box } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { token } from "../theme/theme";
import { usePortfolio } from "./PortfolioProvider";

/** Above every page while the demo is shown: its numbers are nobody's. It can't be put away. */
export function DemoBanner() {
  const { t } = useTranslation();
  const { current } = usePortfolio();
  if (!current?.is_demo) return null;
  return (
    <Box
      component="section"
      data-fb="demo-banner"
      aria-label={t("demo.name")}
      mb={12}
      style={{
        background: token("warn-soft"),
        color: token("warn"),
        borderRadius: 12,
        padding: "10px 14px",
        fontSize: 14,
        display: "flex",
        flexWrap: "wrap",
        gap: "2px 10px",
      }}
    >
      <strong>{t("demo.banner")}</strong>
      <span>{t("demo.bannerNote")}</span>
    </Box>
  );
}

import { Anchor } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { token } from "../../theme/theme";

/** The address's page of deals on nadlan.gov.il, for the person to look at: tik never reads it. */
export function NadlanLink({ url }: { url: string }) {
  const { t } = useTranslation();
  return (
    <Anchor
      href={url}
      target="_blank"
      rel="noreferrer"
      c={token("link")}
      fz={13}
      fw={600}
      style={{ minHeight: 32, display: "inline-flex", alignItems: "center" }}
    >
      {t("realEstate.sales.link")}
    </Anchor>
  );
}

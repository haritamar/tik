import { Anchor } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { token } from "../../theme/theme";

/** Which kind of page a link opens. The API sends only links it made itself, of these kinds. */
function viewOf(url: string) {
  const view = new URL(url).searchParams.get("view");
  return view === "street" || view === "neighborhood" ? view : "address";
}

/** The page of deals of the address, its street or its neighbourhood on nadlan.gov.il, for the
 * person to look at: tik never reads it. */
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
      {t(`realEstate.sales.link.${viewOf(url)}`)}
    </Anchor>
  );
}

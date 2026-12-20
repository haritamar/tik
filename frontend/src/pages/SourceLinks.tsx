import { Anchor } from "@mantine/core";
import { useTranslation } from "react-i18next";

import type { components } from "../api/schema";
import { token } from "../theme/theme";

/** Links a person gave as a source: the site's name first, as that is what to judge them by. */
export function SourceLinks({ links }: { links: components["schemas"]["SourceLinkOut"][] }) {
  const { t } = useTranslation();
  return (
    <ul
      aria-label={t("suggestions.links")}
      style={{ margin: 0, paddingInlineStart: 18, fontSize: 14 }}
    >
      {links.map(({ url, domain }) => (
        <li key={url} style={{ overflowWrap: "anywhere" }}>
          <Anchor href={url} target="_blank" rel="noopener noreferrer" fz={14}>
            <bdi dir="ltr">{domain}</bdi>
          </Anchor>{" "}
          <bdi dir="ltr" style={{ color: token("muted"), fontSize: 13 }}>
            {url}
          </bdi>
        </li>
      ))}
    </ul>
  );
}

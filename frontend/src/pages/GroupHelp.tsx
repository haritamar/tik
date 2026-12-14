import { Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import type { Group } from "../analytics/queries";
import { token } from "../theme/theme";
import { InfoButton } from "./InfoButton";

const GROUPS = ["investments", "retirement"] as const;

/** The one line that says what a portfolio group is (also under Settings' group picker). */
export function groupHelpKey(group: Group): string {
  return `analytics.groupHelp.${group}`;
}

/**
 * An ⓘ button that opens a short explanation of the two groups.
 */
export function GroupHelp() {
  const { t } = useTranslation();
  return (
    <InfoButton label={t("analytics.groupHelp.button")}>
      <Text fz={13} fw={600} mb={4}>
        {t("analytics.groupHelp.title")}
      </Text>
      <dl style={{ margin: 0, fontSize: 14, lineHeight: 1.5 }}>
        {GROUPS.map((g) => (
          <div key={g} style={{ marginBottom: 6 }}>
            <dt style={{ fontWeight: 600 }}>{t(`analytics.groups.${g}`)}</dt>
            <dd style={{ margin: 0, color: token("muted") }}>{t(groupHelpKey(g))}</dd>
          </div>
        ))}
      </dl>
    </InfoButton>
  );
}

import { Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { token } from "../theme/theme";
import type { SummaryOut } from "./queries";

export type Estimate = NonNullable<SummaryOut["lines"][number]["estimate"]>;

/**
 * The footnote under a figure that counts months estimated from a pension account's investment
 * track (after its latest report). Nothing when nothing is estimated.
 */
export function EstimatedFoot({ estimates }: { estimates: readonly Estimate[] }) {
  const { t } = useTranslation();
  if (estimates.length === 0) return null;
  return (
    <Text fz={13} c={token("muted")}>
      {t("analytics.estimatedFoot")}
    </Text>
  );
}

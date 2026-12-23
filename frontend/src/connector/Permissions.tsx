import { Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { token } from "../theme/theme";
import type { Permission } from "./connectorApi";

/** What can be allowed in the demo has words of its own: nothing there is the person's. */
function wordsOf(permission: Permission, demo: boolean): string {
  return demo && (permission === "read" || permission === "details")
    ? `connector.demo.${permission}`
    : `connector.permissions.${permission}`;
}

/** The label of a permission, the same on the consent page and in Settings. */
export function usePermissionLabel(): (permission: Permission, demo?: boolean) => string {
  const { t } = useTranslation();
  return (permission, demo = false) => t(`${wordsOf(permission, demo)}.label`);
}

/**
 * The line under a permission's label: what it shares. `manager` adds, for full details, that
 * the assistant can still prepare data without it (for a manager, while preparing is ticked on
 * the consent page, or allowed in Settings);
 * `others` that the portfolio's managers see that it was allowed.
 */
export function PermissionLine({
  permission,
  manager = false,
  others = false,
  demo = false,
}: {
  permission: Permission;
  manager?: boolean;
  others?: boolean;
  demo?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <Text fz={14} c={token("muted")}>
      {t(`${wordsOf(permission, demo)}.line`)}
      {permission === "details" && manager && ` ${t("connector.permissions.details.withoutIt")}`}
      {permission === "details" && others && ` ${t("connector.permissions.details.managers")}`}
    </Text>
  );
}

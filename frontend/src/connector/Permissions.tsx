import { Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { token } from "../theme/theme";
import type { Permission } from "./connectorApi";

/** The label of a permission, the same on the consent page and in Settings. */
export function usePermissionLabel(): (permission: Permission) => string {
  const { t } = useTranslation();
  return (permission) => t(`connector.permissions.${permission}.label`);
}

/**
 * The line under a permission's label: what it shares. `manager` adds, for full details, that
 * the assistant can still prepare data without it (the consent page, where the role is known);
 * `others` that the portfolio's managers see that it was allowed.
 */
export function PermissionLine({
  permission,
  manager = false,
  others = false,
}: {
  permission: Permission;
  manager?: boolean;
  others?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <Text fz={14} c={token("muted")}>
      {t(`connector.permissions.${permission}.line`)}
      {permission === "details" && manager && ` ${t("connector.permissions.details.withoutIt")}`}
      {permission === "details" && others && ` ${t("connector.permissions.details.managers")}`}
    </Text>
  );
}

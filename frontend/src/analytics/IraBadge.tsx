import { useTranslation } from "react-i18next";

import { Isolated } from "../lib/Isolated";
import { token } from "../theme/theme";

/** Marks an account run as an IRA (`AccountOut.is_ira`: a provident or study fund whose holder
 * picks the securities), which has the same kind as a managed fund. */
export function IraBadge() {
  const { t } = useTranslation();
  return (
    <span
      style={{
        display: "inline-block",
        marginInlineStart: 6,
        padding: "1px 8px",
        borderRadius: 999,
        fontSize: 12,
        whiteSpace: "nowrap",
        background: token("soft"),
        color: token("text"),
      }}
    >
      <Isolated>{t("analytics.ira")}</Isolated>
    </span>
  );
}

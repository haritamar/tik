import { Trans, useTranslation } from "react-i18next";

import { useSecurityName } from "../../analytics/securityNames";
import { useNotAdmin } from "../../auth/useMe";
import { SecurityLink } from "./Notice";

export type FailureDetails = Record<string, unknown>;

const ASSUMED_CURRENCY = "maya_assumed_currency";

/** A Maya file whose fund number a security has in a foreign currency tik only assumed: the
 * security's name opens its details, where an admin corrects the currency. */
export function AssumedCurrency({ details }: { details: FailureDetails }) {
  const { t } = useTranslation();
  const notAdmin = useNotAdmin();
  const nameOf = useSecurityName();
  const { security_id: id, name, currency } = details;
  return (
    <Trans
      t={t}
      i18nKey={`data.upload.${ASSUMED_CURRENCY}`}
      values={{ name: nameOf(id, typeof name === "string" ? name : ""), currency }}
      components={{ security: <SecurityLink id={typeof id === "number" ? id : null} /> }}
      {...(notAdmin ? { context: "notAdmin" } : {})}
    />
  );
}

/** Why an uploaded file wasn't used: the wording of its code, and the detail when it has one. */
export function FileFailure({
  code,
  detail,
  details = {},
}: {
  code: string;
  detail?: string | undefined;
  details?: FailureDetails | undefined;
}) {
  const { t } = useTranslation();
  if (code === ASSUMED_CURRENCY) return <AssumedCurrency details={details} />;
  return (
    <>
      {t(`data.upload.${code}`, { defaultValue: t("data.upload.internal_error") })}
      {detail ? <bdi dir="ltr"> ({detail})</bdi> : null}
    </>
  );
}

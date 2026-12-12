import { useTranslation } from "react-i18next";

/**
 * The first screen, covering the page, while the first answer from the server is pending. The same markup and classes
 * as the inline screen in index.html (which React replaces on mount), so nothing jumps. The
 * "connecting" line shows only when the wait is long (a cold start), `slow`.
 */
export function Splash({ slow }: { slow: boolean }) {
  const { t } = useTranslation();
  return (
    <div className="tik-boot tik-boot--cover" role="status" aria-label={t("app.name")}>
      <div className="tik-boot__mark">{t("app.name")}</div>
      <div className="tik-boot__spin" />
      {slow ? <p className="tik-boot__note">{t("app.connecting")}</p> : null}
    </div>
  );
}

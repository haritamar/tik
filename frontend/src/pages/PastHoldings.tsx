import { useTranslation } from "react-i18next";

import { useSearchParams } from "../lib/useSearchParams";
import { token } from "../theme/theme";

/** Whether past holdings are shown: `?past=1` in the URL (absent = hidden), one per page. */
export function usePastHoldings(): [boolean, (show: boolean) => void] {
  const [params, setParams] = useSearchParams();
  const set = (show: boolean) => {
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (show) next.set("past", "1");
        else next.delete("past");
        return next;
      },
      { replace: true },
    );
  };
  return [params.get("past") === "1", set];
}

/** Splits lines into those held at the scope's end and the past ones. Unknown counts as held, and
 * when nothing is held (a closed account) everything is shown with no control. */
export function splitPast<T>(
  items: readonly T[],
  isHeld: (item: T) => boolean | null | undefined,
  show: boolean,
): { visible: T[]; hidden: number; control: boolean } {
  const held = items.filter((x) => isHeld(x) !== false);
  if (held.length === 0 || held.length === items.length)
    return { visible: [...items], hidden: 0, control: false };
  return {
    visible: show ? [...items] : held,
    hidden: items.length - held.length,
    control: true,
  };
}

/** "Show past holdings (N)" / "Hide past holdings". */
export function PastToggle({
  shown,
  count,
  onToggle,
}: {
  shown: boolean;
  count: number;
  onToggle: () => void;
}) {
  const { t } = useTranslation();
  return (
    <button
      type="button"
      aria-expanded={shown}
      onClick={onToggle}
      style={{
        font: "inherit",
        fontSize: 13,
        alignSelf: "flex-start",
        border: "none",
        borderRadius: 8,
        padding: "6px 10px",
        minHeight: 32,
        cursor: "pointer",
        background: token("soft"),
        color: token("link"),
      }}
    >
      {shown ? t("past.hide") : t("past.show", { n: count })}
    </button>
  );
}

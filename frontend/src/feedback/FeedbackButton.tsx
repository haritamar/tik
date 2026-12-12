import { UnstyledButton } from "@mantine/core";
import type { CSSProperties } from "react";
import { useTranslation } from "react-i18next";

import { Icon } from "../shell/icons";
import { UI_MARK } from "./capture";
import { useFeedback } from "./FeedbackProvider";

/** Starts picking. `style` is the look the place it sits in gives it (a header, a sheet). */
export function FeedbackButton({
  style,
  onStart,
  iconOnly = false,
}: {
  style?: CSSProperties;
  /** Called first, so the place can close itself (a sheet) before picking starts. */
  onStart?: () => void;
  /** Just the icon, named for screen readers (where the header has no room for words). */
  iconOnly?: boolean;
}) {
  const { t } = useTranslation();
  const { start, active } = useFeedback();
  return (
    <UnstyledButton
      {...{ [UI_MARK]: "" }}
      aria-haspopup="dialog"
      aria-label={iconOnly ? t("feedback.button") : undefined}
      disabled={active}
      onClick={() => {
        onStart?.();
        start();
      }}
      style={style}
    >
      <Icon name="feedback" size={20} />
      {!iconOnly && t("feedback.button")}
    </UnstyledButton>
  );
}

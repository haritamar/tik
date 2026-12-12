import { UnstyledButton } from "@mantine/core";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { token } from "../../theme/theme";

const SHOWN = 5;

/** A list cut to its first few items, with a toggle for the rest. */
export function CutList({ children }: { children: ReactNode[] }) {
  const { t } = useTranslation();
  const [open, setOpen] = useState(false);
  return (
    <>
      {open ? children : children.slice(0, SHOWN)}
      {children.length > SHOWN && (
        <UnstyledButton
          mih={44}
          fz={14}
          fw={600}
          c={token("link")}
          aria-expanded={open}
          onClick={() => {
            setOpen((o) => !o);
          }}
          style={{ textAlign: "start" }}
        >
          {open
            ? t("analytics.showFewer")
            : `${t("analytics.showAll")} (${String(children.length)})`}
        </UnstyledButton>
      )}
    </>
  );
}

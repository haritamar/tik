import { Box, UnstyledButton } from "@mantine/core";
import { type ReactNode, useId, useState } from "react";

import { token } from "../theme/theme";

/**
 * An ⓘ button that opens a short explanation. A tap or a key press, never a hover, so it works
 * on a phone and with a screen reader. `label` is the button's accessible name.
 */
export function InfoButton({ label, children }: { label: string; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  return (
    <Box
      style={{ display: "inline-flex", flexDirection: "column", gap: 8, alignItems: "flex-start" }}
    >
      <UnstyledButton
        aria-expanded={open}
        aria-controls={id}
        aria-label={label}
        onClick={() => {
          setOpen((v) => !v);
        }}
        style={{
          minWidth: 44,
          minHeight: 44,
          borderRadius: 999,
          fontSize: 18,
          color: token("link"),
        }}
      >
        <span aria-hidden="true">ⓘ</span>
      </UnstyledButton>
      <Box
        id={id}
        hidden={!open}
        style={{
          background: token("soft"),
          borderRadius: 12,
          padding: "10px 12px",
          maxWidth: 480,
        }}
      >
        {children}
      </Box>
    </Box>
  );
}

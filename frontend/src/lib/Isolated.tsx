import type { ReactNode } from "react";

/** Keeps a number, signed value or Latin name whole inside text of the other direction. */
export function Isolated({ children }: { children: ReactNode }) {
  return <bdi>{children}</bdi>;
}

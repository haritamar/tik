import { useEffect, useState } from "react";

/** Turns true once `active` has stayed true for `ms`; reads false whenever `active` is false. */
export function useSlow(active: boolean, ms = 1000): boolean {
  const [slow, setSlow] = useState(false);
  useEffect(() => {
    if (!active) return;
    const timer = window.setTimeout(() => {
      setSlow(true);
    }, ms);
    return () => {
      window.clearTimeout(timer);
    };
  }, [active, ms]);
  return active && slow;
}

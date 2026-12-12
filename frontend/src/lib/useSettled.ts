import { useState } from "react";

/**
 * The last `value` whose data has arrived: while `settled` is false (the previous figures stay on
 * screen as placeholder data), it keeps the value those figures were fetched for, so a label next to
 * them (a column's "since" date, say) still matches them (old#287).
 */
export function useSettled<T>(value: T, settled: boolean): T {
  const [shown, setShown] = useState(value);
  if (settled && !Object.is(shown, value)) {
    setShown(value);
    return value;
  }
  return shown;
}

import { type PointerEvent, useEffect, useRef, useState } from "react";

/** Pixels a pointer must travel before a press becomes a drag. */
const DRAG_SLOP = 5;

export interface DragRange {
  /** What the drag covers so far, from where it began to where it is; null when none is. */
  shade: { from: number; to: number } | null;
  /** The chart's pointer events, each with the point (or bar) under the pointer. */
  press: (e: PointerEvent, at: number | null) => void;
  move: (e: PointerEvent, at: number | null) => void;
  release: (at: number | null) => void;
  /** Drops the drag, if one is in progress. */
  cancel: () => void;
}

/**
 * A press-and-drag across a chart that picks a range, shared by the charts over time and by
 * year. Mouse and pen only: touch keeps scrolling and the tooltip. `onRange` gets the two ends,
 * lowest first, when the drag is let go; without it nothing is dragged. Escape drops the drag.
 */
export function useDragRange(onRange: ((from: number, to: number) => void) | undefined): DragRange {
  // A drag in progress: where it began, as an index and a screen position.
  const drag = useRef<{ from: number; x: number; moved: boolean } | null>(null);
  const [shade, setShade] = useState<DragRange["shade"]>(null);
  const cancel = () => {
    drag.current = null;
    setShade(null);
  };
  const enabled = onRange !== undefined;
  useEffect(() => {
    if (!enabled) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || !drag.current) return;
      drag.current = null;
      setShade(null);
      // Cancelling the drag is this Escape's whole job; otherwise it goes on (to reset a zoom).
      e.preventDefault();
    };
    // On the document, as a press doesn't focus the chart in every browser; and before the
    // page's own Escape.
    document.addEventListener("keydown", onKey, true);
    return () => {
      document.removeEventListener("keydown", onKey, true);
      // No handler is left to end a drag in progress.
      drag.current = null;
      setShade(null);
    };
  }, [enabled]);
  return {
    shade,
    press: (e, at) => {
      if (!enabled || e.pointerType === "touch" || e.button !== 0 || at === null) return;
      drag.current = { from: at, x: e.clientX, moved: false };
      try {
        e.currentTarget.setPointerCapture(e.pointerId);
      } catch {
        // Not every environment can capture; the drag still ends on pointer up.
      }
    },
    move: (e, at) => {
      const d = drag.current;
      if (!d || at === null) return;
      // The button was let go somewhere we didn't hear (alt-tab, a lost capture).
      if (e.buttons === 0) {
        cancel();
        return;
      }
      // A few pixels of wobble is still a click.
      if (!d.moved && Math.abs(e.clientX - d.x) < DRAG_SLOP) return;
      d.moved = true;
      setShade({ from: d.from, to: at });
    },
    release: (at) => {
      const d = drag.current;
      cancel();
      if (!d?.moved || at === null || at === d.from) return;
      onRange?.(Math.min(d.from, at), Math.max(d.from, at));
    },
    cancel,
  };
}

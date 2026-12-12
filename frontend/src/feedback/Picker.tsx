import { Box, Button, VisuallyHidden } from "@mantine/core";
import { useEffect, useReducer, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";

import { token } from "../theme/theme";
import { labelOf, pickableAt, pickableParent, pickables, roleOf, UI_MARK } from "./capture";

// Picking mode: the page stays as it is (nothing on it is changed, even its hover), an outline
// drawn over the element under the pointer says what a click would choose, and the click is
// taken before the page sees it, so it never follows a link or presses a control. Mouse: hover
// and click. Touch: a tap outlines, then Choose, Bigger or Cancel. Keyboard: Tab or the arrows
// move over what can be picked, Enter chooses, Alt+Up goes to the larger part, Escape cancels.

export type Pointer = "fine" | "coarse";

const Z = 10_000;
const BLOCKED = ["mousedown", "mouseup", "click", "dblclick", "auxclick", "submit"] as const;
// Taken too, so the page's own handlers don't act, but never cancelled: scrolling and the
// touch's own click must keep working.
const SEEN = ["pointerdown", "touchstart"] as const;

function inUi(target: EventTarget | null): boolean {
  return target instanceof Element && target.closest(`[${UI_MARK}]`) !== null;
}

export function Picker({
  onChoose,
  onWhole,
  onCancel,
}: {
  onChoose: (element: HTMLElement, pointer: Pointer) => void;
  onWhole: () => void;
  onCancel: () => void;
}) {
  const { t } = useTranslation();
  const [target, setTarget] = useState<HTMLElement | null>(null);
  const [armed, setArmed] = useState(false); // a touch tap outlined it: the bar is showing
  const [message, setMessage] = useState("");
  const [, redraw] = useReducer((n: number) => n + 1, 0);
  const bar = useRef<HTMLDivElement>(null);
  const pointerType = useRef("mouse");
  const current = useRef<HTMLElement | null>(null);
  const callbacks = useRef({ onChoose, onCancel });
  useEffect(() => {
    callbacks.current = { onChoose, onCancel };
  });

  const pointerOf = (): Pointer => (pointerType.current === "touch" ? "coarse" : "fine");

  const nameOf = (el: HTMLElement): string => {
    const label = labelOf(el);
    return label === "" ? t(`feedback.roles.${roleOf(el)}`, { defaultValue: roleOf(el) }) : label;
  };

  const select = (el: HTMLElement | null, announce = false) => {
    current.current = el;
    setTarget(el);
    if (announce) {
      setMessage(
        el === null ? t("feedback.announce.none") : t("feedback.announce.on", { name: nameOf(el) }),
      );
      el?.scrollIntoView({ block: "nearest" });
    }
  };

  useEffect(() => {
    const buttons = () => [...(bar.current?.querySelectorAll("button") ?? [])];

    const onPointerDown = (e: Event) => {
      if (inUi(e.target)) return;
      if (e.type === "pointerdown")
        pointerType.current = (e as PointerEvent).pointerType || "mouse";
      e.stopPropagation();
      e.stopImmediatePropagation();
    };
    // A focused field of the page would take the keys (and a screen keyboard would stay up).
    if (document.activeElement instanceof HTMLElement && !inUi(document.activeElement))
      document.activeElement.blur();
    const onPointerMove = (e: Event) => {
      if ((e as PointerEvent).pointerType === "touch" || inUi(e.target)) return;
      setArmed(false);
      select(pickableAt(e.target));
    };
    const onBlocked = (e: Event) => {
      if (inUi(e.target)) return;
      e.preventDefault();
      e.stopPropagation();
      e.stopImmediatePropagation();
      if (e.type !== "click" || (e as MouseEvent).detail === 0) return; // not a real click
      const el = pickableAt(e.target);
      if (pointerType.current === "touch") {
        setArmed(el !== null);
        select(el, true);
      } else if (el !== null) {
        callbacks.current.onChoose(el, pointerOf());
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") {
        e.preventDefault();
        e.stopPropagation();
        callbacks.current.onCancel();
        return;
      }
      const onButton = e.target instanceof Element && e.target.closest(`[${UI_MARK}] button`);
      const list = buttons();
      if (onButton !== null && onButton !== false) {
        // Tab walks the banner's buttons, then returns to the page's pickable parts.
        const at = list.indexOf(e.target as HTMLButtonElement);
        const all = pickables();
        if (e.key === "Tab" && !e.shiftKey && at === list.length - 1) {
          e.preventDefault();
          pointerType.current = "keyboard";
          setArmed(false);
          select(all[0] ?? null, true);
        } else if (e.key === "Tab" && e.shiftKey && at === 0) {
          e.preventDefault();
          pointerType.current = "keyboard";
          setArmed(false);
          select(all[all.length - 1] ?? null, true);
        }
        return;
      }
      const rtl = document.documentElement.dir === "rtl";
      const [before, after] = rtl ? ["ArrowRight", "ArrowLeft"] : ["ArrowLeft", "ArrowRight"];
      const back = e.key === "ArrowUp" || e.key === before || (e.key === "Tab" && e.shiftKey);
      const forward = e.key === "ArrowDown" || e.key === after || (e.key === "Tab" && !e.shiftKey);
      if (e.key === "ArrowUp" && e.altKey) {
        e.preventDefault();
        const parent = current.current ? pickableParent(current.current) : null;
        pointerType.current = "keyboard";
        select(parent ?? current.current, true);
      } else if (forward || back) {
        e.preventDefault();
        pointerType.current = "keyboard";
        setArmed(false);
        const all = pickables();
        const at = current.current ? all.indexOf(current.current) : -1;
        const next = at === -1 ? (forward ? 0 : all.length - 1) : at + (forward ? 1 : -1);
        if (next < 0 || next >= all.length) {
          // Past either end: on to the banner's buttons.
          (forward ? list[0] : list[list.length - 1])?.focus();
          select(null);
          setMessage(t("feedback.announce.banner"));
        } else {
          select(all[next] ?? null, true);
        }
      } else if (e.key === "Enter" && current.current !== null) {
        e.preventDefault();
        callbacks.current.onChoose(current.current, "fine");
      }
    };

    for (const name of SEEN) window.addEventListener(name, onPointerDown, true);
    window.addEventListener("pointermove", onPointerMove, true);
    for (const name of BLOCKED) window.addEventListener(name, onBlocked, true);
    window.addEventListener("keydown", onKey, true);
    window.addEventListener("scroll", redraw, true);
    window.addEventListener("resize", redraw);
    return () => {
      for (const name of SEEN) window.removeEventListener(name, onPointerDown, true);
      window.removeEventListener("pointermove", onPointerMove, true);
      for (const name of BLOCKED) window.removeEventListener(name, onBlocked, true);
      window.removeEventListener("keydown", onKey, true);
      window.removeEventListener("scroll", redraw, true);
      window.removeEventListener("resize", redraw);
    };
    // The handlers read what changes through refs; they are set once per picking.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // What was chosen is gone from the page (it re-rendered, a route changed): outline nothing.
  const box = target?.isConnected === true ? target.getBoundingClientRect() : null;

  return createPortal(
    <div {...{ [UI_MARK]: "" }}>
      {box !== null && (
        <Box
          data-testid="feedback-outline"
          aria-hidden="true"
          style={{
            position: "fixed",
            top: box.top - 2,
            left: box.left - 2,
            width: box.width + 4,
            height: box.height + 4,
            outline: `3px solid ${token("accent")}`,
            outlineOffset: 0,
            borderRadius: 8,
            background: token("accent-soft"),
            opacity: 0.55,
            pointerEvents: "none",
            zIndex: Z,
          }}
        />
      )}
      <VisuallyHidden role="status" aria-live="polite">
        {message}
      </VisuallyHidden>
      <Box
        ref={bar}
        role="region"
        aria-label={t("feedback.banner.label")}
        style={{
          position: "fixed",
          insetInline: 12,
          bottom: "calc(var(--tik-picker-bottom, 76px) + env(safe-area-inset-bottom, 0px))",
          zIndex: Z + 1,
          display: "flex",
          flexDirection: "column",
          gap: 8,
          maxWidth: 560,
          marginInline: "auto",
          background: token("card"),
          color: token("text"),
          border: `1px solid ${token("line")}`,
          borderRadius: 16,
          boxShadow: `0 8px 24px ${token("shadow")}`,
          padding: "12px 14px",
        }}
      >
        <span style={{ fontSize: 15, fontWeight: 600 }}>{t("feedback.banner.text")}</span>
        <span style={{ fontSize: 13, color: token("muted") }}>{t("feedback.banner.keys")}</span>
        {armed && target !== null && (
          <Box
            role="group"
            aria-label={t("feedback.touch.label")}
            style={{ display: "flex", flexWrap: "wrap", gap: 8 }}
          >
            <Button
              size="md"
              onClick={() => {
                callbacks.current.onChoose(target, "coarse");
              }}
            >
              {t("feedback.touch.choose")}
            </Button>
            <Button
              size="md"
              variant="default"
              onClick={() => {
                select(pickableParent(target) ?? target, true);
              }}
            >
              {t("feedback.touch.bigger")}
            </Button>
          </Box>
        )}
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
          <Button size="md" variant="default" onClick={onWhole}>
            {t("feedback.banner.whole")}
          </Button>
          <Button size="md" variant="subtle" onClick={onCancel}>
            {t("feedback.banner.cancel")}
          </Button>
        </Box>
      </Box>
    </div>,
    document.body,
  );
}

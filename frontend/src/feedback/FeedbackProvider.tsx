import {
  createContext,
  type ReactNode,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";

import { useLanguage } from "../i18n/LanguageProvider";
import { describe, type PickedElement } from "./capture";
import { FeedbackDialog } from "./FeedbackDialog";
import { Picker, type Pointer } from "./Picker";

// Feedback: the button starts picking, picking ends in the dialog (an element or the whole
// page), and the dialog sends. The provider holds that one flow for the whole app.

type Phase =
  | { name: "idle" }
  | { name: "picking" }
  | { name: "dialog"; element: PickedElement | null; pointer: Pointer };

interface FeedbackState {
  start: () => void;
  active: boolean;
}

const FeedbackContext = createContext<FeedbackState>({ start: () => {}, active: false });

export function useFeedback(): FeedbackState {
  return useContext(FeedbackContext);
}

export function FeedbackProvider({ children }: { children: ReactNode }) {
  const { language } = useLanguage();
  const [phase, setPhase] = useState<Phase>({ name: "idle" });
  // Where focus was when picking began, so it can go back there when picking ends.
  const opener = useRef<HTMLElement | null>(null);
  const value = useMemo<FeedbackState>(
    () => ({
      start: () => {
        opener.current =
          document.activeElement instanceof HTMLElement ? document.activeElement : null;
        setPhase({ name: "picking" });
      },
      active: phase.name !== "idle",
    }),
    [phase.name],
  );
  const idle = phase.name === "idle";
  useEffect(() => {
    // After the commit: the button is enabled again by now.
    if (!idle || opener.current === null) return;
    // The opener may be gone (the phone's More sheet closed): then the tab that opened the
    // sheet, else the page's main landmark.
    const target = opener.current.isConnected
      ? opener.current
      : (document.querySelector<HTMLElement>("[data-more-tab]") ??
        document.querySelector<HTMLElement>("main"));
    if (target !== null) {
      if (target.tabIndex < 0 && !target.hasAttribute("tabindex")) target.tabIndex = -1;
      target.focus();
    }
    opener.current = null;
  }, [idle]);
  const stop = () => {
    setPhase({ name: "idle" });
  };
  return (
    <FeedbackContext.Provider value={value}>
      {children}
      {phase.name === "picking" && (
        <Picker
          onChoose={(el, pointer) => {
            setPhase({ name: "dialog", element: describe(el, language), pointer });
          }}
          onWhole={() => {
            setPhase({ name: "dialog", element: null, pointer: "fine" });
          }}
          onCancel={stop}
        />
      )}
      {phase.name === "dialog" && (
        <FeedbackDialog element={phase.element} pointer={phase.pointer} onClose={stop} />
      )}
    </FeedbackContext.Provider>
  );
}

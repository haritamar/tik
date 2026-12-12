import { DirectionProvider, useDirection } from "@mantine/core";
import type { i18n as I18n } from "i18next";
import { createContext, type ReactNode, useContext, useEffect, useMemo, useState } from "react";
import { I18nextProvider } from "react-i18next";

import {
  applyDocumentLanguage,
  createI18n,
  directionOf,
  type Language,
  rememberLanguage,
  storedLanguage,
} from ".";

interface LanguageState {
  language: Language;
  setLanguage: (language: Language) => void;
}

const LanguageContext = createContext<LanguageState | null>(null);

function SyncDirection({ language }: { language: Language }) {
  const { setDirection } = useDirection();
  useEffect(() => {
    setDirection(directionOf(language));
    applyDocumentLanguage(language);
  }, [language, setDirection]);
  return null;
}

/**
 * The UI language and direction. It starts from the browser's last choice; when the
 * user's own locale is known (see Users and portfolios in the plan), pass it as
 * `userLanguage` and it wins. `onChange` saves the user's choice (UserLanguageProvider
 * sends it to the API); the browser remembers it too, for the next first paint.
 */
export function LanguageProvider({
  children,
  userLanguage,
  onChange,
  i18n,
}: {
  children: ReactNode;
  userLanguage?: Language | undefined;
  onChange?: ((language: Language) => void) | undefined;
  i18n?: I18n;
}) {
  const [chosen, setChosen] = useState<Language>(() => userLanguage ?? storedLanguage());
  const language = userLanguage ?? chosen;
  const [instance] = useState(() => i18n ?? createI18n(language));

  useEffect(() => {
    if (instance.language !== language) void instance.changeLanguage(language);
  }, [instance, language]);

  useEffect(() => {
    if (userLanguage) rememberLanguage(userLanguage);
  }, [userLanguage]);

  const value = useMemo<LanguageState>(
    () => ({
      language,
      setLanguage: (next) => {
        rememberLanguage(next);
        setChosen(next);
        onChange?.(next);
      },
    }),
    [language, onChange],
  );

  return (
    <LanguageContext.Provider value={value}>
      <I18nextProvider i18n={instance}>
        <DirectionProvider initialDirection={directionOf(language)} detectDirection={false}>
          <SyncDirection language={language} />
          {children}
        </DirectionProvider>
      </I18nextProvider>
    </LanguageContext.Provider>
  );
}

export function useLanguage(): LanguageState {
  const state = useContext(LanguageContext);
  if (!state) throw new Error("useLanguage outside LanguageProvider");
  return state;
}

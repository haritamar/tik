import { MantineProvider } from "@mantine/core";
import { useSyncExternalStore } from "react";

import { LanguageProvider } from "../../i18n/LanguageProvider";
import { cssVariablesResolver, theme } from "../../theme/theme";
import { ROWS_KEY } from "./answer";
import type { Host } from "./host";
import { StagedRows } from "./StagedRows";

/** The view with the assistant's theme, in the language the person has in tik. */
export function View({ host, env = "default" }: { host: Host; env?: "default" | "test" }) {
  const state = useSyncExternalStore(host.subscribe, host.state);
  const own = state.answer?._meta?.[ROWS_KEY]?.language;
  return (
    <MantineProvider
      theme={theme}
      forceColorScheme={state.theme}
      cssVariablesResolver={cssVariablesResolver}
      env={env}
    >
      <LanguageProvider userLanguage={own ?? state.language}>
        <StagedRows state={state} open={host.open} />
      </LanguageProvider>
    </MantineProvider>
  );
}

import { MantineProvider } from "@mantine/core";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";

import { ApiFailure, isBusy } from "../api/client";
import { useDataVersion } from "../api/dataVersion";
import { FeedbackProvider } from "../feedback/FeedbackProvider";
import { UserLanguageProvider } from "../i18n/UserLanguageProvider";
import { PortfolioProvider } from "../portfolio/PortfolioProvider";
import { colorSchemeManager, cssVariablesResolver, theme } from "../theme/theme";

/** Tries after the first for a busy server: 2 + 4 + 8 + 16 s, about 30 s before the error shows. */
export const BUSY_RETRIES = 4;
const BUSY_FIRST_DELAY_MS = 2000;

/**
 * A busy server (429, 503, 504) is asked again with backoff before the page shows an error; a
 * request the server refused as such (another 4xx) is not asked again; anything else (a 500, no
 * response) once, as before.
 */
export function shouldRetry(failureCount: number, error: unknown): boolean {
  if (isBusy(error)) return failureCount < BUSY_RETRIES;
  if (error instanceof ApiFailure && error.status !== null && error.status < 500) return false;
  return failureCount < 1;
}

export function retryDelay(failureCount: number, error: unknown): number {
  // failureCount is 0 before the first retry (TanStack's own default delay is the second line).
  if (isBusy(error)) return BUSY_FIRST_DELAY_MS * 2 ** failureCount;
  return Math.min(1000 * 2 ** failureCount, 30_000);
}

export function createQueryClient(): QueryClient {
  return new QueryClient({
    defaultOptions: {
      queries: { staleTime: 30_000, retry: shouldRetry, retryDelay, refetchOnWindowFocus: false },
    },
  });
}

function DataVersionWatcher({ client }: { client: QueryClient }) {
  useDataVersion(client);
  return null;
}

export function Providers({
  children,
  queryClient,
  env = "default",
}: {
  children: ReactNode;
  queryClient?: QueryClient;
  env?: "default" | "test";
}) {
  const [client] = useState(() => queryClient ?? createQueryClient());
  return (
    <QueryClientProvider client={client}>
      <DataVersionWatcher client={client} />
      <MantineProvider
        theme={theme}
        colorSchemeManager={colorSchemeManager}
        defaultColorScheme="auto"
        cssVariablesResolver={cssVariablesResolver}
        env={env}
      >
        <UserLanguageProvider>
          <PortfolioProvider>
            <FeedbackProvider>{children}</FeedbackProvider>
          </PortfolioProvider>
        </UserLanguageProvider>
      </MantineProvider>
    </QueryClientProvider>
  );
}

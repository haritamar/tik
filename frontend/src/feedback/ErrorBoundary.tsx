import { Alert, Button, Group, Stack } from "@mantine/core";
import { Component, createContext, type ReactNode, useContext } from "react";
import { useTranslation } from "react-i18next";
import { useLocation } from "wouter";

import { reportCrash, routePattern } from "./crashReport";

// A screen that fails to render shows a short message with "Try again" and "Reload" instead of a
// blank app, and tells the server only its type, where it was and the route pattern. Boundaries
// nest: each passes its own path (the names from the outside in) down by context.

const PathContext = createContext<readonly string[]>([]);

// A page's code that can't be loaded (an upgrade renamed its files) fails again on every render:
// only a reload fetches the new files, so "Try again" reloads for it.
const LOAD_FAILURE =
  /dynamically imported module|importing a module script|loading (css )?chunk|ChunkLoadError|unable to preload css/i;

function isLoadFailure(error: Error): boolean {
  return LOAD_FAILURE.test(error.message) || LOAD_FAILURE.test(error.name);
}

function reload(): void {
  window.location.reload();
}

function Fallback({ reset }: { reset: () => void }) {
  const { t } = useTranslation();
  return (
    <Alert color="red" title={t("errors.crash.title")} role="alert" m="md">
      <Stack gap="sm" align="flex-start">
        {t("errors.crash.body")}
        <Group gap="sm">
          <Button variant="light" color="red" onClick={reset}>
            {t("errors.retry")}
          </Button>
          <Button variant="subtle" color="red" onClick={reload}>
            {t("errors.crash.reload")}
          </Button>
        </Group>
      </Stack>
    </Alert>
  );
}

interface Props {
  /** The boundary's name in the path: `shell`, `page:returns`. */
  name: string;
  /** The route's pattern, as the router matched it. */
  route: string;
  /** Starts the boundary fresh when it changes (the page's route). */
  resetKey?: string | undefined;
  path: readonly string[];
  children: ReactNode;
}

class Boundary extends Component<Props, { failed: boolean; load: boolean }> {
  override state = { failed: false, load: false };

  static getDerivedStateFromError(error: unknown): { failed: boolean; load: boolean } {
    return { failed: true, load: error instanceof Error && isLoadFailure(error) };
  }

  override componentDidCatch(error: Error): void {
    // Only the error itself: never React's component stack.
    reportCrash(error, [...this.props.path, this.props.name], this.props.route);
  }

  override componentDidUpdate(prev: Props): void {
    if (prev.resetKey !== this.props.resetKey && this.state.failed) this.reset();
  }

  reset = (): void => {
    this.setState({ failed: false, load: false });
  };

  override render() {
    if (this.state.failed) return <Fallback reset={this.state.load ? reload : this.reset} />;
    return (
      <PathContext.Provider value={[...this.props.path, this.props.name]}>
        {this.props.children}
      </PathContext.Provider>
    );
  }
}

/** Catches a render failure below it; `resetKey` (e.g. the route) clears a failure on change. */
export function ErrorBoundary({
  name,
  resetKey,
  children,
}: {
  name: string;
  resetKey?: string;
  children: ReactNode;
}) {
  const path = useContext(PathContext);
  const [location] = useLocation();
  return (
    <Boundary name={name} route={routePattern(location)} resetKey={resetKey} path={path}>
      {children}
    </Boundary>
  );
}

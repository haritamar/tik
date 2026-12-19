import { lazy, Suspense, useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";
import { Route, Router, Switch, useLocation } from "wouter";

import { Splash } from "./app/Splash";
import { useSlow } from "./app/useSlow";
import { PrivacyPage } from "./auth/PrivacyPage";
import { useSignedOut } from "./auth/signedOut";
import { SignInPage } from "./auth/SignInPage";
import { useMe } from "./auth/useMe";
import { pageName } from "./feedback/crashReport";
import { ErrorBoundary } from "./feedback/ErrorBoundary";
import { useHashLocation } from "./lib/useHashLocation";
import { useSearchParams } from "./lib/useSearchParams";
import { CardSkeleton } from "./pages/common";
import { NotFoundPage, PlaceholderPage } from "./pages/Page";
import { paramsOf } from "./pages/routeParams";
import { PAGES } from "./shell/nav";
import { Shell } from "./shell/Shell";

// Each page is its own chunk, loaded when first visited; the shell stays in the main one.
const AllocationPage = lazy(() =>
  import("./pages/allocation/AllocationPage").then((m) => ({ default: m.AllocationPage })),
);
const ConnectPage = lazy(() =>
  import("./connector/ConnectPage").then((m) => ({ default: m.ConnectPage })),
);
const ConnectErrorPage = lazy(() =>
  import("./connector/ConnectPage").then((m) => ({ default: m.ConnectErrorPage })),
);
const CostsPage = lazy(() =>
  import("./pages/costs/CostsPage").then((m) => ({ default: m.CostsPage })),
);
const DataPage = lazy(() =>
  import("./pages/dataPage/DataPage").then((m) => ({ default: m.DataPage })),
);
const HomePage = lazy(() => import("./pages/home/HomePage").then((m) => ({ default: m.HomePage })));
const RealEstatePage = lazy(() =>
  import("./pages/realEstate/RealEstatePage").then((m) => ({ default: m.RealEstatePage })),
);
const ReturnsPage = lazy(() =>
  import("./pages/returns/ReturnsPage").then((m) => ({ default: m.ReturnsPage })),
);
const SettingsPage = lazy(() =>
  import("./pages/settings/SettingsPage").then((m) => ({ default: m.SettingsPage })),
);
const TransactionsPage = lazy(() =>
  import("./pages/transactions/TransactionsPage").then((m) => ({ default: m.TransactionsPage })),
);

const BUILT = new Set(["home", "returns", "allocation", "realEstate", "costs"]);

/** Drops the previous page's params (a range, an open drawer) when the route changes, so they
 * don't follow the portfolio to another page. */
function DropOtherPagesParams() {
  const [path] = useLocation();
  const [params, setParams] = useSearchParams();
  const seen = useRef(path);
  useEffect(() => {
    if (seen.current === path) return;
    seen.current = path;
    const keep = paramsOf(path);
    const stale = [...params.keys()].filter((k) => !keep.includes(k));
    if (stale.length === 0) return;
    setParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        for (const k of stale) next.delete(k);
        return next;
      },
      { replace: true },
    );
  }, [path, params, setParams]);
  return null;
}

// Hash routes (#/returns): `tik serve` serves the built files as they are, so a deep
// link needs no server-side fallback to index.html.
export function App() {
  const { t } = useTranslation();
  const [path] = useHashLocation();
  const signedOut = useSignedOut();
  // The first answer from the server may wait for a cold start: until it comes, the same first
  // screen as index.html's covers the page, with a "connecting" line once the wait is long. A
  // failed answer (including signed out) uncovers the page, as before.
  const waiting = useMe().isPending && !signedOut;
  const slow = useSlow(waiting);
  // The privacy page is public. Anything else, once the server says nobody is signed in (hosted),
  // is the sign-in page.
  if (path === "/privacy") return <PrivacyPage />;
  // Why an assistant's request went no further, signed in or not.
  if (path === "/connect") {
    return (
      <Suspense fallback={null}>
        <ConnectErrorPage />
      </Suspense>
    );
  }
  if (signedOut || path === "/signin") return <SignInPage />;
  // The consent page an assistant sends the person to (not in the navigation): a page of its own.
  const connect = /^\/connect\/([^/]+)$/.exec(path);
  if (connect?.[1] !== undefined) {
    return (
      <>
        {waiting ? <Splash slow={slow} /> : null}
        <Suspense fallback={null}>
          <ConnectPage requestKey={connect[1]} />
        </Suspense>
      </>
    );
  }
  return (
    <>
      {waiting ? <Splash slow={slow} /> : null}
      <Router hook={useHashLocation}>
        <ErrorBoundary name="shell">
          <Shell>
            <DropOtherPagesParams />
            <ErrorBoundary name={pageName(path)} resetKey={path}>
              <Suspense fallback={<CardSkeleton lines={6} />}>
                <Switch>
                  <Route path="/">
                    <HomePage />
                  </Route>
                  <Route path="/returns">
                    <ReturnsPage />
                  </Route>
                  <Route path="/allocation">
                    <AllocationPage />
                  </Route>
                  <Route path="/real-estate">
                    <RealEstatePage />
                  </Route>
                  <Route path="/costs">
                    <CostsPage />
                  </Route>
                  {PAGES.filter((page) => !BUILT.has(page.id)).map((page) => (
                    <Route key={page.id} path={page.path}>
                      {page.id === "data" ? (
                        <DataPage />
                      ) : page.id === "transactions" ? (
                        <TransactionsPage />
                      ) : page.id === "settings" ? (
                        <SettingsPage />
                      ) : (
                        <PlaceholderPage title={t(page.label)} />
                      )}
                    </Route>
                  ))}
                  <Route>
                    <NotFoundPage />
                  </Route>
                </Switch>
              </Suspense>
            </ErrorBoundary>
          </Shell>
        </ErrorBoundary>
      </Router>
    </>
  );
}

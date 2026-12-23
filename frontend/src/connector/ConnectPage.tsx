import { Alert, Box, Checkbox, Radio, Stack, Text, Title } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { ApiFailure } from "../api/client";
import { ErrorBoundary } from "../feedback/ErrorBoundary";
import { formatDate } from "../lib/format";
import { CardSkeleton, ErrorState } from "../pages/common";
import { ActionButton, errorCode, Note } from "../pages/dataPage/ui";
import { usePortfolio } from "../portfolio/PortfolioProvider";
import { LanguageToggle } from "../shell/controls";
import { token } from "../theme/theme";
import {
  type Consent,
  type ConsentConnection,
  type ConsentPortfolio,
  KNOWN_PERMISSIONS,
  type Permission,
  useAnswerRequest,
  useConnectRequest,
} from "./connectorApi";
import { PermissionLine, usePermissionLabel } from "./Permissions";
import { sendBack } from "./sendBack";

// The consent page (docs/plan/21-connector-for-ai-assistants.md, "Sign-in and access"): an
// assistant sends the person here through the server, to say which portfolio it may use and
// what it may do. A page of its own, outside the shell, like the sign-in page. The demo is offered
// apart from the person's own portfolios, and has no id: the API names it by null.

const MAX_CONNECTIONS = 10;
const KNOWN_ERRORS = ["unknown_assistant", "bad_request", "request_too_long"] as const;

function Frame({ children }: { children: React.ReactNode }) {
  const { t } = useTranslation();
  return (
    <Box
      component="main"
      mih="100vh"
      style={{ display: "flex", alignItems: "center", justifyContent: "center", padding: 16 }}
    >
      <Stack
        gap={20}
        maw={560}
        w="100%"
        p={28}
        style={{
          background: token("card"),
          border: `1px solid ${token("line")}`,
          borderRadius: 16,
        }}
      >
        <Box style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
          <Box style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <img
              src="/favicon.svg"
              alt=""
              width={36}
              height={36}
              style={{ display: "block", borderRadius: 8 }}
            />
            <Text fw={700} fz={22}>
              {t("app.name")}
            </Text>
          </Box>
          <LanguageToggle />
        </Box>
        {children}
      </Stack>
    </Box>
  );
}

function HomeLink() {
  const { t } = useTranslation();
  return (
    <Text fz={14}>
      <a href="/#/" style={{ color: token("accent-text") }}>
        {t("connector.home")}
      </a>
    </Text>
  );
}

/** A plain page: a title, what happened and a way home. */
function Plain({ title, body }: { title: string; body: string }) {
  return (
    <Frame>
      <Title order={1} fz={24}>
        {title}
      </Title>
      <Text role="alert">{body}</Text>
      <HomeLink />
    </Frame>
  );
}

/** `#/connect` with the server's `?error=`: the request never got as far as a consent. */
export function ConnectErrorPage() {
  const { t } = useTranslation();
  const code = new URLSearchParams(window.location.search).get("error");
  const known = (KNOWN_ERRORS as readonly (string | null)[]).includes(code);
  return (
    <Plain
      title={t("connector.errorPage.title")}
      body={t(known ? `connector.errorPage.${String(code)}` : "connector.errorPage.other")}
    />
  );
}

function newest(connections: readonly ConsentConnection[]): ConsentConnection | undefined {
  return [...connections].sort((a, b) => b.agreed_at.localeCompare(a.agreed_at))[0];
}

function whenText(iso: string): string {
  return formatDate(iso.slice(0, 10));
}

const DEMO = "demo";

function ConsentForm({ requestKey, consent }: { requestKey: string; consent: Consent }) {
  const { t } = useTranslation();
  const label = usePermissionLabel();
  const { current } = usePortfolio();
  const { agree, decline } = useAnswerRequest(requestKey);
  const { portfolios, connections } = consent;
  const hasDemo = consent.demo != null; // the release before this one doesn't name it
  const nothing = portfolios.length === 0 && !hasDemo;
  // Null is the demo, also when there is nothing to choose: then the page offers nothing.
  const [portfolioId, setPortfolioId] = useState<number | null>(() => {
    const latest = newest(
      connections.filter((c) =>
        c.portfolio_id === null ? hasDemo : portfolios.some((p) => p.id === c.portfolio_id),
      ),
    );
    if (latest) return latest.portfolio_id;
    if (hasDemo && current?.is_demo === true) return null;
    if (current && portfolios.some((p) => p.id === current.id)) return current.id;
    return portfolios[0]?.id ?? null;
  });
  const isDemo = portfolioId === null;
  const portfolio: ConsentPortfolio | undefined = portfolios.find((p) => p.id === portfolioId);
  const here = connections.filter((c) => c.portfolio_id === portfolioId);
  // The connection being renewed, or null to add one. With none here, there is nothing to choose.
  const [renew, setRenew] = useState<number | null>(() => {
    const latest = newest(connections.filter((c) => c.portfolio_id === portfolioId));
    return latest?.id ?? null;
  });
  // Never ticked beforehand, whatever was asked or is allowed now.
  const [ticked, setTicked] = useState<readonly Permission[]>([]);
  const [sent, setSent] = useState(false);

  const renewing = here.find((c) => c.id === renew);
  const cannotAdd = consent.full;
  // Adding is the only choice when nothing is here to renew; when it is refused too, nothing can be agreed.
  const cannotAgree = nothing || (renewing === undefined && cannotAdd);
  const pending = agree.isPending || decline.isPending;
  const locked = pending || sent;

  const offered = ((isDemo ? consent.demo : portfolio?.offered) ?? []).filter((p) =>
    KNOWN_PERMISSIONS.includes(p),
  );

  function choosePortfolio(id: number | null) {
    setPortfolioId(id);
    setRenew(newest(connections.filter((c) => c.portfolio_id === id))?.id ?? null);
    setTicked([]);
  }

  function chooseConnection(id: number | null) {
    setRenew(id);
    setTicked([]);
  }

  function answer(send: () => Promise<string>) {
    send().then(
      (address) => {
        setSent(true);
        sendBack(address);
      },
      () => undefined,
    );
  }

  const error = agree.error ?? decline.error;
  const errorText = error
    ? t(`data.errors.${errorCode(error)}`, { defaultValue: t("data.errors.unknown") })
    : null;
  // A request that is gone can't be answered again: only the way back to the assistant is left.
  const gone = error instanceof ApiFailure && error.code === "connect_request_not_found";

  const noteFor = (permission: Permission): string | null => {
    if (permission === "read") return null;
    if (renewing?.allowed.includes(permission) === true) return t("connector.consent.allowedNow");
    if (consent.asked.includes(permission)) return t("connector.consent.asked");
    return null;
  };

  const own = portfolios.map((p) => (
    <option key={p.id} value={p.id}>
      {p.name}
    </option>
  ));

  return (
    <Frame>
      <Title order={1} fz={24}>
        {t("connector.consent.title")}
      </Title>
      <Stack gap={4}>
        <Text fz={14} c={token("muted")}>
          {t("connector.consent.nameLabel")}
        </Text>
        <Text fw={600} style={{ overflowWrap: "anywhere" }}>
          <bdi>{consent.name}</bdi>
        </Text>
      </Stack>
      <Stack gap={4}>
        <Text fz={14} c={token("muted")}>
          {t("connector.consent.hostLabel")}
        </Text>
        <Text fw={700} fz={20} style={{ overflowWrap: "anywhere" }} data-fb="connect-host">
          <bdi dir="ltr">{consent.host}</bdi>
        </Text>
        <Text fz={14}>{t("connector.consent.hostNote")}</Text>
      </Stack>
      {consent.on_this_computer && (
        <Alert color="orange" role="alert">
          {t("connector.consent.computerWarning")}
        </Alert>
      )}
      <Note tone="soft">{t("connector.consent.shared")}</Note>

      {nothing ? (
        <Text>{t("connector.consent.noPortfolios")}</Text>
      ) : (
        <>
          <Box component="label" style={{ display: "flex", flexDirection: "column", gap: 6 }}>
            <span style={{ fontSize: 14, fontWeight: 500 }}>
              {t("connector.consent.portfolio")}
            </span>
            <select
              value={portfolioId ?? DEMO}
              disabled={locked}
              onChange={(e) => {
                const { value } = e.currentTarget;
                choosePortfolio(value === DEMO ? null : Number(value));
              }}
              style={{
                minHeight: 44,
                borderRadius: 12,
                padding: "0 10px",
                fontSize: 15,
                border: `1px solid ${token("line")}`,
                background: token("card"),
                color: token("text"),
              }}
            >
              {hasDemo && portfolios.length > 0 ? (
                <optgroup label={t("connector.consent.own")}>{own}</optgroup>
              ) : (
                own
              )}
              {hasDemo && <option value={DEMO}>{t("connector.demo.name")}</option>}
            </select>
          </Box>
          {isDemo && <Note tone="soft">{t("connector.demo.note")}</Note>}

          {here.length > 0 && (
            <Radio.Group
              value={renew === null ? "add" : String(renew)}
              onChange={(v) => {
                chooseConnection(v === "add" ? null : Number(v));
              }}
              label={t("connector.consent.which")}
              description={t("connector.consent.renewNote")}
            >
              <Stack gap={8} mt={8}>
                {here.map((c) => (
                  <Radio
                    key={c.id}
                    value={String(c.id)}
                    disabled={locked}
                    label={t("connector.consent.renew", {
                      agreed: whenText(c.agreed_at),
                      used:
                        c.last_used_at === null
                          ? t("connector.consent.neverUsed")
                          : whenText(c.last_used_at),
                    })}
                  />
                ))}
                <Radio
                  value="add"
                  disabled={locked || cannotAdd}
                  label={t("connector.consent.add")}
                  description={
                    cannotAdd
                      ? t("connector.consent.full", { count: MAX_CONNECTIONS })
                      : t("connector.consent.addNote")
                  }
                />
              </Stack>
            </Radio.Group>
          )}
          {here.length === 0 && cannotAdd && (
            <Note tone="warn" role="alert">
              {t("connector.consent.fullNoneHere", { count: MAX_CONNECTIONS })}
            </Note>
          )}

          <Stack gap={12} role="group" aria-label={t("connector.consent.permissions")}>
            <Text fw={600}>{t("connector.consent.permissions")}</Text>
            {offered.map((permission) => {
              const note = noteFor(permission);
              const isRead = permission === "read";
              return (
                <Stack key={permission} gap={2}>
                  <Checkbox
                    label={label(permission, isDemo)}
                    checked={isRead || ticked.includes(permission)}
                    disabled={isRead || locked}
                    onChange={(e) => {
                      const on = e.currentTarget.checked;
                      setTicked((prev) => [
                        ...prev.filter((p) => p !== permission),
                        ...(on ? [permission] : []),
                      ]);
                    }}
                  />
                  <PermissionLine
                    permission={permission}
                    manager={portfolio?.role === "manage" && ticked.includes("prepare")}
                    others={portfolio?.has_other_members === true}
                    demo={isDemo}
                  />
                  {note !== null && (
                    <Text fz={14} fw={500} role="note">
                      {note}
                    </Text>
                  )}
                </Stack>
              );
            })}
          </Stack>
        </>
      )}

      {errorText !== null && (
        <Alert color="red" role="alert">
          {errorText}
        </Alert>
      )}
      <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
        {!nothing && !gone && (
          <ActionButton
            primary
            loading={agree.isPending}
            disabled={locked || cannotAgree}
            onClick={() => {
              answer(() =>
                agree.mutateAsync({
                  portfolio_id: portfolioId,
                  allow: ["read", ...offered.filter((p) => p !== "read" && ticked.includes(p))],
                  renew: renewing?.id ?? null,
                }),
              );
            }}
          >
            {t("connector.consent.allow")}
          </ActionButton>
        )}
        {!gone && (
          <ActionButton
            loading={decline.isPending}
            disabled={locked}
            onClick={() => {
              answer(() => decline.mutateAsync());
            }}
          >
            {t("connector.consent.decline")}
          </ActionButton>
        )}
      </Box>
      {gone && <HomeLink />}
    </Frame>
  );
}

/** The consent page for the request `requestKey`. */
export function ConnectPage({ requestKey }: { requestKey: string }) {
  const { t } = useTranslation();
  const request = useConnectRequest(requestKey);
  let body: React.ReactNode;
  if (request.isPending) {
    body = (
      <Frame>
        <CardSkeleton lines={6} />
      </Frame>
    );
  } else if (request.isError) {
    const gone =
      request.error instanceof ApiFailure && request.error.code === "connect_request_not_found";
    body = gone ? (
      <Plain title={t("connector.gone.title")} body={t("connector.gone.body")} />
    ) : (
      <Frame>
        <ErrorState retry={() => void request.refetch()} />
        <HomeLink />
      </Frame>
    );
  } else {
    body = <ConsentForm requestKey={requestKey} consent={request.data} />;
  }
  return <ErrorBoundary name="page:connect">{body}</ErrorBoundary>;
}

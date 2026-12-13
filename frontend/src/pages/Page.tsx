import { Alert, Anchor, Button, Loader, Stack, Text, Title } from "@mantine/core";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { usePortfolio } from "../portfolio/PortfolioProvider";
import { token } from "../theme/theme";

export function PageTitle({ children }: { children: ReactNode }) {
  return (
    <Title order={1} fz={26} fw={700}>
      {children}
    </Title>
  );
}

/** Loading, error and "no portfolio yet" states every page shares. */
export function PortfolioGate({ children }: { children: ReactNode }) {
  const { t } = useTranslation();
  const { current, demo, choose, isLoading, isError, retry } = usePortfolio();
  if (isLoading) return <Loader aria-label={t("app.loading")} />;
  if (isError)
    return (
      <Alert color="red" title={t("errors.load")}>
        <Button variant="light" color="red" onClick={retry}>
          {t("errors.retry")}
        </Button>
      </Alert>
    );
  if (!current)
    return (
      <Stack gap={8} p={24} style={{ background: token("card"), borderRadius: 20 }}>
        <Text>{t("home.noPortfolio")}</Text>
        <Anchor href="#/data" c={token("link")}>
          {t("home.toData")}
        </Anchor>
        {demo && (
          <Anchor
            component="button"
            type="button"
            c={token("link")}
            ta="start"
            onClick={() => {
              choose(demo.id);
            }}
          >
            {t("demo.open")}
          </Anchor>
        )}
      </Stack>
    );
  return <>{children}</>;
}

/** A page built in Phase 10: its title, and a note that it comes next. */
export function PlaceholderPage({
  title,
  needsPortfolio = true,
}: {
  title: string;
  needsPortfolio?: boolean;
}) {
  const { t } = useTranslation();
  const note = (
    <Text c={token("muted")} mt={12}>
      {t("pages.comingSoon")}
    </Text>
  );
  return (
    <Stack gap={16}>
      <PageTitle>{title}</PageTitle>
      {needsPortfolio ? <PortfolioGate>{note}</PortfolioGate> : note}
    </Stack>
  );
}

export function NotFoundPage() {
  const { t } = useTranslation();
  return (
    <Stack gap={12}>
      <PageTitle>{t("pages.notFound")}</PageTitle>
      <Anchor href="#/" c={token("link")}>
        {t("pages.backHome")}
      </Anchor>
    </Stack>
  );
}

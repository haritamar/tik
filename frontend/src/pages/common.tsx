import { Alert, Anchor, Button, Skeleton, Stack, Text, Title } from "@mantine/core";
import type { CSSProperties, ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { token } from "../theme/theme";

/** A white (dark: near-black) card, the page's building block. */
export function Card({
  children,
  style,
  padding = "24px 26px",
  component: Component = "section",
  fb = "card",
  ...rest
}: {
  children: ReactNode;
  style?: CSSProperties;
  padding?: string;
  component?: "section" | "div";
  /** The card's `data-fb` name (feedback picking): a short lowercase word, never data. */
  fb?: string;
  "aria-label"?: string;
  "aria-labelledby"?: string;
  id?: string;
  tabIndex?: number;
}) {
  return (
    <Component
      {...rest}
      data-fb={fb}
      style={{
        background: token("card"),
        borderRadius: 20,
        padding,
        display: "flex",
        flexDirection: "column",
        gap: 12,
        minWidth: 0,
        ...style,
      }}
    >
      {children}
    </Component>
  );
}

export function CardTitle({ children, id }: { children: ReactNode; id?: string }) {
  return (
    <Title order={2} fz={19} fw={600} id={id}>
      {children}
    </Title>
  );
}

/** Grey bars where a card's content will be. */
export function CardSkeleton({ lines = 3, height = 18 }: { lines?: number; height?: number }) {
  const { t } = useTranslation();
  return (
    <Stack gap={10} aria-busy="true" aria-label={t("app.loading")}>
      {Array.from({ length: lines }, (_, i) => (
        <Skeleton
          key={i}
          height={i === 0 ? height * 2 : height}
          width={i === 0 ? "60%" : "90%"}
          radius="md"
        />
      ))}
    </Stack>
  );
}

/** A request that failed: what went wrong, and a way to try again. */
export function ErrorState({ retry }: { retry: () => void }) {
  const { t } = useTranslation();
  return (
    <Alert color="red" title={t("errors.load")} role="alert">
      <Button variant="light" color="red" onClick={retry}>
        {t("errors.retry")}
      </Button>
    </Alert>
  );
}

/** Nothing to show yet: says why, and what to do next. */
export function EmptyState({
  children,
  action,
}: {
  children: ReactNode;
  action?: { href: string; label: string };
}) {
  return (
    <Stack gap={6} align="flex-start">
      <Text c={token("muted")}>{children}</Text>
      {action && (
        <Anchor
          href={action.href}
          c={token("link")}
          fw={600}
          style={{ minHeight: 32, display: "inline-flex", alignItems: "center" }}
        >
          {action.label}
        </Anchor>
      )}
    </Stack>
  );
}

/** A segmented choice (scope, nominal or real, a range), with the chosen one pressed. */
export function Segmented<T extends string>({
  label,
  options,
  value,
  onChange,
  background = token("card"),
}: {
  label: string;
  options: readonly { value: T; label: string; disabled?: boolean }[];
  value: T;
  onChange: (value: T) => void;
  background?: string;
}) {
  return (
    <div
      role="group"
      aria-label={label}
      style={{
        display: "flex",
        flexWrap: "wrap",
        gap: 4,
        background,
        padding: 4,
        borderRadius: 12,
      }}
    >
      {options.map((o) => {
        const on = o.value === value;
        return (
          <button
            key={o.value}
            type="button"
            aria-pressed={on}
            disabled={o.disabled}
            onClick={() => {
              onChange(o.value);
            }}
            style={{
              font: "inherit",
              border: "none",
              cursor: o.disabled ? "not-allowed" : "pointer",
              minHeight: 36,
              padding: "7px 14px",
              borderRadius: 9,
              fontSize: 14,
              background: on ? token("accent-soft") : "transparent",
              color: on ? token("accent-text") : o.disabled ? token("muted") : token("nav-text"),
              fontWeight: on ? 600 : 400,
              opacity: o.disabled ? 0.6 : 1,
            }}
          >
            {o.label}
          </button>
        );
      })}
    </div>
  );
}

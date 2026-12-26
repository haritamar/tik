import { Anchor, Box, Button, type ButtonProps, Stack, Text, Title } from "@mantine/core";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";

import { ApiFailure } from "../../api/client";
import { token } from "../../theme/theme";

// Small building blocks the Data page's sections share.

export function Panel({
  labelledBy,
  children,
  padding = "22px 20px",
  fb,
}: {
  labelledBy: string;
  children: ReactNode;
  padding?: string;
  /** The section's `data-fb` name (feedback picking): a short lowercase word, never data. */
  fb?: string;
}) {
  return (
    <Box
      component="section"
      data-fb={fb}
      aria-labelledby={labelledBy}
      style={{ background: token("card"), borderRadius: 20, padding, scrollMarginTop: 88 }}
    >
      <Stack gap={16}>{children}</Stack>
    </Box>
  );
}

export function SectionTitle({
  id,
  title,
  note,
  order = 2,
}: {
  id: string;
  title: ReactNode;
  note?: ReactNode;
  order?: 2 | 3;
}) {
  return (
    <Stack gap={4}>
      <Title id={id} order={order} fz={order === 2 ? 19 : 17} fw={600}>
        {title}
      </Title>
      {note !== undefined && (
        <Text fz={14} c={token("muted")}>
          {note}
        </Text>
      )}
    </Stack>
  );
}

/** A 44px button in the page's look: primary (accent) or plain (outlined). */
export function ActionButton({
  primary = false,
  children,
  ...props
}: ButtonProps & {
  primary?: boolean;
  onClick?: () => void;
  type?: "button" | "submit";
  "aria-describedby"?: string;
  "aria-label"?: string;
}) {
  return (
    <Button
      type="button"
      mih={44}
      radius={12}
      fz={15}
      fw={primary ? 600 : 400}
      variant={primary ? "filled" : "default"}
      styles={{ label: { whiteSpace: "normal", lineHeight: 1.3 } }}
      {...props}
    >
      {children}
    </Button>
  );
}

/** A tinted note: good news, a warning, or neutral. */
export function Note({
  tone,
  children,
  role,
}: {
  tone: "gain" | "warn" | "soft" | "loss";
  children: ReactNode;
  role?: "status" | "alert";
}) {
  const colors = {
    gain: ["gain-soft", "gain"],
    warn: ["warn-soft", "warn"],
    loss: ["loss-soft", "loss"],
    soft: ["soft", "text"],
  } as const;
  const [bg, fg] = colors[tone];
  return (
    <Box
      role={role}
      style={{
        background: token(bg),
        color: token(fg),
        borderRadius: 12,
        padding: "10px 12px",
        fontSize: 14,
        lineHeight: 1.5,
      }}
    >
      {children}
    </Box>
  );
}

/** The error's code, for `data.errors.<code>` (anything else reads as the generic message). */
export function errorCode(error: unknown): string {
  return error instanceof ApiFailure ? error.code : "unknown";
}

/** What a failed request says, in words: nothing while there is no error. */
export function ErrorNote({ error }: { error: unknown }) {
  const { t } = useTranslation();
  if (!error) return null;
  return (
    <Note tone="loss" role="alert">
      {t(`data.errors.${errorCode(error)}`, { defaultValue: t("data.errors.unknown") })}
    </Note>
  );
}

/** The id of a staged import's card, so a fetch can take the portfolio to it. */
export function importCardId(importId: number): string {
  return `import-${String(importId)}`;
}

/** The id of a part of a staged import's card, so a link in the card can move to it. */
export function cardPartId(
  importId: number,
  part: `${"step" | "row" | "conflict"}-${string}` | "totals" | "asks",
): string {
  return `${importCardId(importId)}-${part}`;
}

/** What makes an element one a `JumpLink` can move to: its top stays clear of the page's header. */
export function jumpTarget(id: string) {
  return { id, tabIndex: -1, style: { scrollMarginTop: 88 } } as const;
}

/** A link that moves to, and focuses, the first of these elements (by id) that is on the page. */
export function JumpLink({
  to,
  block = "start",
  children,
}: {
  to: readonly [string, ...string[]];
  block?: "start" | "center";
  children: ReactNode;
}) {
  return (
    <a
      href={`#${to[0]}`}
      onClick={(e) => {
        e.preventDefault(); // the address after # is the app's page
        const target = to.map((id) => document.getElementById(id)).find((el) => el !== null);
        target?.scrollIntoView({ behavior: "smooth", block });
        target?.focus({ preventScroll: true });
      }}
      style={{ color: token("link") }}
    >
      {children}
    </a>
  );
}

/** Scrolls to a staged import's card and focuses it, once it has been drawn. */
export function revealImport(importId: number, tries = 40): void {
  // A retry can outlive the page (or a test's document): then there is nothing to reveal.
  if (typeof document === "undefined") return;
  const card = document.getElementById(importCardId(importId));
  if (card) {
    card.scrollIntoView({ behavior: "smooth", block: "center" });
    card.focus();
  } else if (tries > 0) {
    window.setTimeout(() => {
      revealImport(importId, tries - 1);
    }, 100);
  }
}

const TICK_MS = 100;

/**
 * Takes a link to a card (by its element's id) on a page that is still loading: the card's top stays at the top of the screen while the sections above it grow, until `settled` holds
 * for a moment, 10 seconds passed, or the person does something on the page.
 */
export function revealCard(id: string, settled: () => boolean): void {
  const touched = new AbortController();
  for (const kind of ["wheel", "touchstart", "pointerdown", "keydown"])
    window.addEventListener(
      kind,
      () => {
        touched.abort();
      },
      { signal: touched.signal, passive: true },
    );
  let focused = false;
  let calm = 0;
  const place = (tries: number) => {
    if (touched.signal.aborted || typeof document === "undefined") return;
    const card = document.getElementById(id);
    if (card) {
      card.scrollIntoView({ block: "start" });
      if (!focused) card.focus({ preventScroll: true });
      focused = true;
      calm = settled() ? calm + 1 : 0;
    }
    if (calm >= 5 || tries === 0)
      touched.abort(); // the listeners go with it
    else
      window.setTimeout(() => {
        place(tries - 1);
      }, TICK_MS);
  };
  place(100);
}

/** Takes a link from outside tik to a staged import's card. */
export function revealLinked(importId: number, settled: () => boolean): void {
  revealCard(importCardId(importId), settled);
}

/** The id of the box on Data that lists the staged files and approves them. */
export const STAGED_ID = "staged-files";

/**
 * Takes a link from another page to Data's staged files, once they are drawn. The sections above
 * them grow while they load, so it waits for `settled` first, though never more than 2 seconds.
 */
export function revealStaged(settled: () => boolean, tries = 40): void {
  if (typeof document === "undefined") return;
  const box = document.getElementById(STAGED_ID);
  if (box && (settled() || tries <= 20)) {
    box.scrollIntoView({ block: "start" });
    box.focus({ preventScroll: true });
  } else if (tries > 0) {
    window.setTimeout(() => {
      revealStaged(settled, tries - 1);
    }, 100);
  }
}

/** What a fetch that worked did: saved the report, left it to confirm, or found nothing new. */
export function fetchedKey(job: { import_id: number | null; saved: boolean }) {
  if (job.saved) return "data.fetch.saved";
  return job.import_id === null ? "data.fetch.nothingNew" : "data.fetch.done";
}

/**
 * Why a fetch failed, in words: keys that are missing (locally the variables to set, hosted a
 * pointer to Settings), keys that can't be read, a token the broker rejected, a refused
 * connection, or the broker's own message (English).
 */
export function FetchFailure({
  code,
  names,
  message,
}: {
  code: string | null | undefined;
  names: readonly string[];
  message: string | null | undefined;
}) {
  const { t } = useTranslation();
  if (code === "keys_missing" && names.length > 0) {
    return <>{t("data.fetch.keysMissing", { names: names.join(", ") })}</>;
  }
  if (code === "keys_missing" || code === "keys_unreadable") {
    return (
      <>
        {t(code === "keys_missing" ? "data.fetch.keysMissingHosted" : "data.fetch.keysUnreadable")}{" "}
        <Anchor href="#/settings">{t("data.fetch.toSettings")}</Anchor>
      </>
    );
  }
  if (code === "token_expired" || code === "token_invalid" || code === "token_ip") {
    return (
      <>
        {t(`data.fetch.${code}`)}{" "}
        {names.length > 0 ? (
          t("data.fetch.replaceToken", { names: names.join(", ") })
        ) : (
          <Anchor href="#/settings">{t("data.fetch.toSettings")}</Anchor>
        )}
      </>
    );
  }
  if (code === "fetch_refused") return <>{t("data.fetch.fetch_refused")}</>;
  return (
    <>
      {t("data.fetch.failed")}{" "}
      <span lang="en" dir="auto">
        {message}
      </span>
    </>
  );
}

/** Where a shared security's edit controls would be, for a user who isn't the administrator. */
export function AdminOnlyEdits() {
  const { t } = useTranslation();
  return (
    <Text fz={13} c={token("muted")}>
      {t("security.adminOnly")}
    </Text>
  );
}

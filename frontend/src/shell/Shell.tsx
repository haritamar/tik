import { AppShell, Box, Drawer, Group, UnstyledButton } from "@mantine/core";
import { useDisclosure, useMediaQuery } from "@mantine/hooks";
import { type ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { useLocation } from "wouter";

import { FeedbackButton } from "../feedback/FeedbackButton";
import { PeopleNotice } from "../people/PeopleNotice";
import { DemoBanner } from "../portfolio/DemoBanner";
import { Invitations } from "../portfolio/Invitations";
import { useDataAttention } from "../portfolio/useOpenQuestions";
import { token } from "../theme/theme";
import {
  AccountMenu,
  LanguageToggle,
  MoreAccount,
  PortfolioSwitcher,
  QuestionsBadge,
  ThemeToggle,
  UpdateButton,
  useHostedUser,
} from "./controls";
import { Icon } from "./icons";
import { InstallBanner } from "./InstallBanner";
import { HEADER_PAGES, MORE_PAGES, type PageDef, PHONE_QUERY, TAB_PAGES } from "./nav";

const HEADER_HEIGHT = 68;
const NAV_LINK_GAP = 4;
const ROW_GAP = 24;
const HEADER_PADDING = 24;
const PHONE_HEADER_HEIGHT = 64;
const TAB_BAR_HEIGHT = 64;
// Installed on a phone's home screen (viewport-fit=cover in index.html), the page runs under
// the status bar, the notch and the home indicator; these insets are 0 everywhere else.
const SAFE_TOP = "env(safe-area-inset-top, 0px)";
const SAFE_BOTTOM = "env(safe-area-inset-bottom, 0px)";
const SAFE_SIDES = {
  paddingLeft: "env(safe-area-inset-left, 0px)",
  paddingRight: "env(safe-area-inset-right, 0px)",
} as const;

/** Horizontal padding that also clears the notch in landscape. */
function sidePadding(px: number) {
  return {
    paddingLeft: `max(${String(px)}px, env(safe-area-inset-left, 0px))`,
    paddingRight: `max(${String(px)}px, env(safe-area-inset-right, 0px))`,
  } as const;
}

function href(page: PageDef): string {
  return `#${page.path}`;
}

function Logo({ withName }: { withName: boolean }) {
  const { t } = useTranslation();
  return (
    <a
      href="#/"
      data-header-logo
      aria-label={t("app.homeLink")}
      style={{
        display: "flex",
        alignItems: "center",
        gap: 10,
        textDecoration: "none",
        color: token("text"),
        flex: "none",
      }}
    >
      <img
        src="/favicon.svg"
        alt=""
        width={32}
        height={32}
        style={{ display: "block", borderRadius: 8 }}
      />
      {withName && (
        <Box component="span" fw={700} fz={20}>
          {t("app.name")}
        </Box>
      )}
    </a>
  );
}

function DesktopNav({ active, questions }: { active: string; questions: number | null }) {
  const { t } = useTranslation();
  return (
    <nav aria-label={t("nav.main")} data-header-nav>
      <Group gap={NAV_LINK_GAP}>
        {HEADER_PAGES.map((page) => {
          const current = page.path === active;
          return (
            <a
              key={page.id}
              href={href(page)}
              aria-current={current ? "page" : undefined}
              style={{
                display: "inline-flex",
                alignItems: "center",
                gap: 6,
                padding: "8px 14px",
                borderRadius: 999,
                textDecoration: "none",
                whiteSpace: "nowrap",
                fontSize: 15,
                fontWeight: current ? 600 : 400,
                background: current ? token("accent-soft") : "transparent",
                color: current ? token("accent-text") : token("nav-text"),
              }}
            >
              {t(page.label)}
              {page.id === "data" && <QuestionsBadge count={questions} />}
            </a>
          );
        })}
      </Group>
    </nav>
  );
}

function DesktopActions({ active }: { active: string }) {
  const { t } = useTranslation();
  const hosted = useHostedUser() !== null;
  return (
    <Group gap={10} wrap="nowrap" data-header-actions style={{ flex: "none" }}>
      <PortfolioSwitcher />
      <LanguageToggle />
      <ThemeToggle />
      <UpdateButton />
      <FeedbackButton
        iconOnly
        style={{
          width: 44,
          height: 44,
          borderRadius: 12,
          border: `1px solid ${token("line")}`,
          background: token("card"),
          color: token("text"),
          display: "flex",
          alignItems: "center",
          justifyContent: "center",
        }}
      />
      {hosted ? (
        <AccountMenu active={active === "/settings"} />
      ) : (
        <a
          href="#/settings"
          aria-label={t("nav.settings")}
          aria-current={active === "/settings" ? "page" : undefined}
          style={{
            width: 44,
            height: 44,
            borderRadius: 999,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            background: active === "/settings" ? token("accent-soft") : token("soft"),
            color: token("text"),
          }}
        >
          <Icon name="user" size={20} />
        </a>
      )}
    </Group>
  );
}

/**
 * Whether the header fits on one row: the logo, every navigation link at its natural width
 * and the actions, side by side. Measured from the rendered elements (link widths don't
 * depend on wrapping), so it holds for any language, portfolio name or badge.
 */
export function headerFitsOneRow(container: HTMLElement): boolean {
  if (container.clientWidth === 0) return true; // not laid out (yet): nothing to measure
  const width = (selector: string) =>
    [...container.querySelectorAll<HTMLElement>(selector)].reduce((w, el) => w + el.offsetWidth, 0);
  const links = container.querySelectorAll("[data-header-nav] a").length;
  const need =
    width("[data-header-logo]") +
    width("[data-header-nav] a") +
    NAV_LINK_GAP * Math.max(0, links - 1) +
    width("[data-header-actions]") +
    2 * ROW_GAP;
  return need <= container.clientWidth - 2 * HEADER_PADDING;
}

/**
 * One row when everything fits, else the navigation on a row of its own (wrapping further
 * if it must). Reports its height, so the fixed header always holds it: nothing is clipped.
 */
function DesktopHeader({
  active,
  questions,
  onHeight,
}: {
  active: string;
  questions: number | null;
  onHeight: (height: number) => void;
}) {
  const container = useRef<HTMLDivElement>(null);
  const [twoRows, setTwoRows] = useState(false);

  // Measured after every render (the content may have changed) and on every size change of
  // the parts, which stay the same elements; the observer calls the latest measure through a ref.
  const measure = useRef(() => {});
  useLayoutEffect(() => {
    const el = container.current;
    measure.current = () => {
      if (!el) return;
      setTwoRows(!headerFitsOneRow(el));
      onHeight(Math.max(HEADER_HEIGHT, Math.ceil(el.getBoundingClientRect().height)));
    };
    measure.current();
  });
  useLayoutEffect(() => {
    const el = container.current;
    if (!el) return;
    const observer = new ResizeObserver(() => {
      measure.current();
    });
    observer.observe(el);
    el.querySelectorAll("[data-header-logo], [data-header-actions], [data-header-nav] a").forEach(
      (part) => {
        observer.observe(part);
      },
    );
    return () => {
      observer.disconnect();
    };
  }, []);

  // One grid whose keyed parts only change places: a switch, which a late answer can cause at any
  // moment (the portfolio's name, the badge), must not remount them, or a control in use loses its
  // focus and its open menu (#23). They move in the document too, so Tab
  // follows what is seen; React gives the focus back to an element it moved.
  const logo = <Logo key="logo" withName />;
  const nav = (
    <Box key="nav" style={{ minWidth: 0, gridColumn: twoRows ? "1 / -1" : undefined }}>
      <DesktopNav active={active} questions={questions} />
    </Box>
  );
  const actions = (
    <Box key="actions" style={{ justifySelf: "end" }}>
      <DesktopActions active={active} />
    </Box>
  );
  return (
    <Box
      ref={container}
      px={HEADER_PADDING}
      pb={twoRows ? 8 : 0}
      maw={1248}
      mx="auto"
      data-layout={twoRows ? "two-rows" : "one-row"}
      style={{
        display: "grid",
        gridTemplateColumns: twoRows ? "auto minmax(0, 1fr)" : "auto minmax(0, 1fr) auto",
        gridTemplateRows: twoRows
          ? `${String(HEADER_HEIGHT)}px auto`
          : `${String(HEADER_HEIGHT)}px`,
        columnGap: ROW_GAP,
        alignItems: "center",
      }}
    >
      {twoRows ? [logo, actions, nav] : [logo, nav, actions]}
    </Box>
  );
}

function PhoneHeader() {
  return (
    <Group h="100%" px={16} gap={6} wrap="nowrap">
      <Logo withName={false} />
      <Box style={{ flex: 1, minWidth: 0 }}>
        <PortfolioSwitcher compact />
      </Box>
      <LanguageToggle />
      <ThemeToggle />
      <UpdateButton short />
    </Group>
  );
}

function TabBar({
  active,
  questions,
  moreOpen,
  onMore,
}: {
  active: string;
  questions: number | null;
  moreOpen: boolean;
  onMore: () => void;
}) {
  const { t } = useTranslation();
  const inMore = MORE_PAGES.some((p) => p.path === active);
  const tabStyle = (current: boolean) =>
    ({
      display: "flex",
      flexDirection: "column",
      alignItems: "center",
      justifyContent: "center",
      gap: 3,
      height: "100%",
      fontSize: 11,
      textDecoration: "none",
      fontWeight: current ? 600 : 400,
      color: current ? token("accent-text") : token("nav-text"),
    }) as const;
  return (
    <nav
      aria-label={t("nav.main")}
      style={{ display: "grid", gridTemplateColumns: "repeat(5, minmax(0, 1fr))", height: "100%" }}
    >
      {TAB_PAGES.map((page) => {
        const current = page.path === active;
        return (
          <a
            key={page.id}
            href={href(page)}
            aria-current={current ? "page" : undefined}
            style={tabStyle(current)}
          >
            {page.icon && <Icon name={page.icon} size={22} />}
            {t(page.label)}
          </a>
        );
      })}
      <UnstyledButton
        onClick={onMore}
        data-more-tab=""
        aria-expanded={moreOpen}
        aria-haspopup="dialog"
        style={tabStyle(moreOpen || inMore)}
      >
        <Box style={{ position: "relative", display: "flex" }}>
          <Icon name="more" size={22} />
          <Box style={{ position: "absolute", top: -6, insetInlineEnd: -14 }}>
            <QuestionsBadge count={questions} />
          </Box>
        </Box>
        {t("nav.more")}
      </UnstyledButton>
    </nav>
  );
}

function MoreSheet({
  opened,
  onClose,
  active,
  questions,
}: {
  opened: boolean;
  onClose: () => void;
  active: string;
  questions: number | null;
}) {
  const { t } = useTranslation();
  return (
    <Drawer
      opened={opened}
      onClose={onClose}
      position="bottom"
      size="auto"
      title={t("nav.more")}
      radius="lg"
      styles={{ body: { paddingBottom: `calc(var(--mantine-spacing-md) + ${SAFE_BOTTOM})` } }}
      overlayProps={{ backgroundOpacity: 0.45 }}
    >
      <nav aria-label={t("nav.more")}>
        {MORE_PAGES.map((page) => {
          const current = page.path === active;
          return (
            <a
              key={page.id}
              href={href(page)}
              onClick={onClose}
              aria-current={current ? "page" : undefined}
              style={{
                display: "flex",
                alignItems: "center",
                gap: 10,
                minHeight: 48,
                padding: "0 14px",
                borderRadius: 12,
                textDecoration: "none",
                fontSize: 16,
                fontWeight: current ? 600 : 400,
                color: current ? token("accent-text") : token("text"),
              }}
            >
              {t(page.label)}
              {page.id === "data" && <QuestionsBadge count={questions} />}
            </a>
          );
        })}
        <FeedbackButton
          onStart={onClose}
          style={{
            display: "flex",
            alignItems: "center",
            gap: 10,
            minHeight: 48,
            padding: "0 14px",
            borderRadius: 12,
            fontSize: 16,
            width: "100%",
            color: token("text"),
          }}
        />
        <MoreAccount onDone={onClose} />
      </nav>
    </Drawer>
  );
}

/** The shared header on every page, and the phone shell below 720px. */
export function Shell({ children }: { children: ReactNode }) {
  const [location] = useLocation();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const [desktopHeight, setDesktopHeight] = useState(HEADER_HEIGHT);
  const [moreOpen, more] = useDisclosure(false);
  const questions = useDataAttention();

  useEffect(() => {
    if (!phone) more.close();
  }, [phone, more]);

  return (
    <AppShell
      header={{
        height: `calc(${String(phone ? PHONE_HEADER_HEIGHT : desktopHeight)}px + ${SAFE_TOP})`,
      }}
      footer={{ height: `calc(${String(TAB_BAR_HEIGHT)}px + ${SAFE_BOTTOM})`, collapsed: !phone }}
      padding={0}
    >
      <AppShell.Header
        data-fb="header"
        style={{
          background: token("card"),
          borderColor: token("line"),
          paddingTop: SAFE_TOP,
          ...SAFE_SIDES,
        }}
      >
        {phone ? (
          <PhoneHeader />
        ) : (
          <DesktopHeader active={location} questions={questions} onHeight={setDesktopHeight} />
        )}
      </AppShell.Header>
      <AppShell.Main data-fb="page">
        <Box maw={1248} mx="auto" py={phone ? 16 : 28} style={sidePadding(phone ? 12 : 24)}>
          <DemoBanner />
          <InstallBanner />
          <Invitations />
          {location === "/" && <PeopleNotice />}
          {children}
        </Box>
      </AppShell.Main>
      {phone && (
        <AppShell.Footer
          data-fb="tabs"
          style={{
            background: token("card"),
            borderColor: token("line"),
            paddingBottom: SAFE_BOTTOM,
            ...SAFE_SIDES,
          }}
        >
          <TabBar active={location} questions={questions} moreOpen={moreOpen} onMore={more.open} />
        </AppShell.Footer>
      )}
      <MoreSheet opened={moreOpen} onClose={more.close} active={location} questions={questions} />
    </AppShell>
  );
}

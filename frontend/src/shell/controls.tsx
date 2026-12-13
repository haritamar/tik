import {
  ActionIcon,
  Badge,
  Button,
  Menu,
  Modal,
  Text,
  UnstyledButton,
  useComputedColorScheme,
  useMantineColorScheme,
  VisuallyHidden,
} from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useLocation } from "wouter";

import { signOut } from "../auth/signOut";
import { useMe } from "../auth/useMe";
import { useLanguage } from "../i18n/LanguageProvider";
import { NewPortfolioForm } from "../portfolio/NewPortfolio";
import { usePortfolio } from "../portfolio/PortfolioProvider";
import { token } from "../theme/theme";
import { Icon } from "./icons";

const CONTROL = { width: 44, height: 44 } as const;

export function LanguageToggle() {
  const { t } = useTranslation();
  const { language, setLanguage } = useLanguage();
  const next = language === "he" ? "en" : "he";
  return (
    <UnstyledButton
      onClick={() => {
        setLanguage(next);
      }}
      aria-label={`${t("header.languageShort")}, ${t("header.switchLanguage")}`}
      lang={next}
      style={{
        ...CONTROL,
        borderRadius: 12,
        border: `1px solid ${token("line")}`,
        background: token("card"),
        color: token("text"),
        fontWeight: 600,
        fontSize: 14,
        textAlign: "center",
      }}
    >
      {t("header.languageShort")}
    </UnstyledButton>
  );
}

export function ThemeToggle() {
  const { t } = useTranslation();
  const { setColorScheme } = useMantineColorScheme();
  const computed = useComputedColorScheme("light");
  const dark = computed === "dark";
  return (
    <ActionIcon
      variant="default"
      onClick={() => {
        setColorScheme(dark ? "light" : "dark");
      }}
      aria-label={dark ? t("header.toLight") : t("header.toDark")}
      style={{ ...CONTROL, borderRadius: 12, background: token("card"), color: token("text") }}
    >
      <Icon name={dark ? "sun" : "moon"} size={18} />
    </ActionIcon>
  );
}

/**
 * Which portfolio is shown, the others to switch to, the demo (apart from them) and a new one. With
 * no portfolio of one's own yet it is there only to open the demo.
 */
export function PortfolioSwitcher({ compact = false }: { compact?: boolean }) {
  const { t } = useTranslation();
  const { portfolios, demo, current, choose } = usePortfolio();
  const [, navigate] = useLocation();
  const [creating, setCreating] = useState(false);
  if (!current && !demo) return null;
  const name = current?.is_demo ? t("demo.name") : current?.name;
  return (
    <>
      <Menu position="bottom-start" withinPortal>
        <Menu.Target>
          <UnstyledButton
            aria-label={name ? t("header.portfolioShown", { name }) : t("header.choosePortfolio")}
            style={{
              display: "flex",
              alignItems: "center",
              gap: 8,
              height: 44,
              padding: "0 12px",
              borderRadius: 12,
              border: compact ? "none" : `1px solid ${token("line")}`,
              color: token("text"),
              fontWeight: compact ? 600 : 400,
              minWidth: 0,
              maxWidth: compact ? "100%" : 220,
            }}
          >
            <Text inherit truncate>
              {name ?? t("header.choosePortfolio")}
            </Text>
            <Icon name="chevron" size={14} />
          </UnstyledButton>
        </Menu.Target>
        <Menu.Dropdown>
          {portfolios.length > 0 && <Menu.Label>{t("header.portfolio")}</Menu.Label>}
          {portfolios.map((p) => (
            <Menu.Item
              key={p.id}
              onClick={() => {
                choose(p.id);
              }}
              aria-current={p.id === current?.id ? "true" : undefined}
              fw={p.id === current?.id ? 600 : 400}
            >
              {p.name}
            </Menu.Item>
          ))}
          {demo && (
            <>
              {portfolios.length > 0 && <Menu.Divider />}
              <Menu.Label>{t("demo.banner")}</Menu.Label>
              <Menu.Item
                onClick={() => {
                  choose(demo.id);
                }}
                aria-current={current?.is_demo ? "true" : undefined}
                fw={current?.is_demo ? 600 : 400}
              >
                {t("demo.name")}
              </Menu.Item>
            </>
          )}
          <Menu.Divider />
          <Menu.Item
            onClick={() => {
              setCreating(true);
            }}
          >
            {t("header.newPortfolio")}
          </Menu.Item>
        </Menu.Dropdown>
      </Menu>
      <Modal
        opened={creating}
        onClose={() => {
          setCreating(false);
        }}
        title={t("data.newPortfolio.title")}
        centered
      >
        <Text fz={14} c={token("muted")} mb={12}>
          {t("header.newPortfolioNote")}
        </Text>
        <NewPortfolioForm
          onCreated={() => {
            setCreating(false);
            navigate("/data");
          }}
        />
      </Modal>
    </>
  );
}

export function UpdateButton({ short = false }: { short?: boolean }) {
  const { t } = useTranslation();
  return (
    <Button component="a" href="#/data" h={44} radius={12} px={short ? 12 : 16}>
      {short ? t("header.updateShort") : t("header.updateData")}
    </Button>
  );
}

/** What needs attention next to Data (open questions and overdue accounts); nothing while it is unknown or zero. */
export function QuestionsBadge({ count }: { count: number | null }) {
  const { t } = useTranslation();
  if (!count) return null;
  return (
    <>
      <Badge
        size="sm"
        circle={count < 10}
        aria-hidden="true"
        style={{ background: token("badge"), color: token("on-badge") }}
      >
        {count}
      </Badge>
      <VisuallyHidden>{t("nav.dataAttention", { count })}</VisuallyHidden>
    </>
  );
}

/** Whether someone is signed in with Google (hosted): the local user has nothing to sign out of. */
export function useHostedUser(): { email: string } | null {
  const me = useMe().data;
  return me && !me.is_local ? { email: me.email } : null;
}

/** The header's account menu, hosted: who is signed in, Settings, Privacy and Sign out. */
export function AccountMenu({ active }: { active: boolean }) {
  const { t } = useTranslation();
  const user = useHostedUser();
  return (
    <Menu position="bottom-end" withinPortal>
      <Menu.Target>
        <UnstyledButton
          aria-label={t("header.account")}
          style={{
            ...CONTROL,
            borderRadius: 999,
            display: "flex",
            alignItems: "center",
            justifyContent: "center",
            background: active ? token("accent-soft") : token("soft"),
            color: token("text"),
          }}
        >
          <Icon name="user" size={20} />
        </UnstyledButton>
      </Menu.Target>
      <Menu.Dropdown>
        {user && (
          <Menu.Label>
            <bdi dir="ltr">{t("header.signedInAs", { email: user.email })}</bdi>
          </Menu.Label>
        )}
        <Menu.Item component="a" href="#/settings">
          {t("header.settings")}
        </Menu.Item>
        <Menu.Item component="a" href="#/privacy">
          {t("header.privacy")}
        </Menu.Item>
        <Menu.Divider />
        <Menu.Item
          onClick={() => {
            void signOut();
          }}
        >
          {t("header.signOut")}
        </Menu.Item>
      </Menu.Dropdown>
    </Menu>
  );
}

/** The phone's version, in the "More" sheet: the same three entries as the account menu. */
export function MoreAccount({ onDone }: { onDone: () => void }) {
  const { t } = useTranslation();
  const user = useHostedUser();
  if (!user) return null;
  const row = {
    display: "flex",
    alignItems: "center",
    minHeight: 48,
    padding: "0 14px",
    borderRadius: 12,
    fontSize: 16,
    width: "100%",
    color: token("text"),
    textDecoration: "none",
  } as const;
  return (
    <>
      <Text fz={13} c={token("muted")} px={14} pt={8}>
        <bdi dir="ltr">{t("header.signedInAs", { email: user.email })}</bdi>
      </Text>
      <a href="#/privacy" onClick={onDone} style={row}>
        {t("header.privacy")}
      </a>
      <UnstyledButton
        onClick={() => {
          void signOut();
        }}
        style={row}
      >
        {t("header.signOut")}
      </UnstyledButton>
    </>
  );
}

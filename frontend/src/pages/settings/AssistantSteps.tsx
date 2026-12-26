import { Anchor, Box, Stack, Text, UnstyledButton } from "@mantine/core";
import { type ReactNode, useId, useState } from "react";
import { useTranslation } from "react-i18next";

import type { Permission } from "../../connector/connectorApi";
import { PermissionLine, usePermissionLabel } from "../../connector/Permissions";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { token } from "../../theme/theme";
import { ActionButton } from "../dataPage/ui";

// How to connect an assistant, and what to ask it first (User interface: Settings). The steps name
// the assistants' own menus, as their help pages did on the day docs/plan/21, "What assistants
// require" says: check them there again before changing the wording.

const HELP = {
  claude:
    "https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp",
  claudeCode: "https://code.claude.com/docs/en/mcp",
  chatgpt: "https://help.openai.com/en/articles/12584461",
} as const;

/** Its own steps in each, before and after the ones on tik's page. */
const ASSISTANTS = [
  {
    id: "claude",
    before: ["open", "add", "connect"],
    after: ["use"],
    notes: ["files", "phone", "team"],
  },
  { id: "claudeCode", before: ["run", "signIn"], after: ["use"], notes: ["computer"] },
  { id: "chatgpt", before: ["open", "add"], after: ["use"], notes: ["files", "plans"] },
] as const;

/** Requests to copy, each with the permission it needs. */
const REQUESTS = [
  { id: "bills", needs: "prepare" },
  { id: "missing", needs: "read" },
  { id: "earned", needs: "details" },
] as const satisfies readonly { id: string; needs: Permission }[];

/** A text to copy, in a box, with its button. */
function CopyLine({ text, what, code = false }: { text: string; what: string; code?: boolean }) {
  const { t } = useTranslation();
  const [copied, setCopied] = useState(false);
  return (
    <Box style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "center" }}>
      <Box
        component={code ? "code" : "span"}
        dir={code ? "ltr" : undefined}
        style={{
          flex: "1 1 240px",
          minWidth: 0,
          overflowWrap: "anywhere",
          padding: "10px 12px",
          borderRadius: 12,
          background: token("soft"),
          fontSize: 14,
          textAlign: code ? "left" : "start",
        }}
      >
        {text}
      </Box>
      <ActionButton
        aria-label={`${t(copied ? "settings.assistants.copied" : "settings.assistants.copy")}: ${what}`}
        onClick={() => {
          navigator.clipboard.writeText(text).then(
            () => {
              setCopied(true);
            },
            () => undefined,
          );
        }}
      >
        {copied ? t("settings.assistants.copied") : t("settings.assistants.copy")}
      </ActionButton>
    </Box>
  );
}

/** A line that opens what is under it, on its own. */
function Fold({ title, children }: { title: string; children: ReactNode }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  return (
    <Box style={{ borderTop: `1px solid ${token("soft")}` }}>
      <UnstyledButton
        aria-expanded={open}
        aria-controls={open ? id : undefined}
        onClick={() => {
          setOpen(!open);
        }}
        style={{
          display: "flex",
          justifyContent: "space-between",
          alignItems: "center",
          gap: 8,
          width: "100%",
          minHeight: 44,
          fontSize: 15,
          fontWeight: 500,
        }}
      >
        {title}
        <span aria-hidden="true" style={{ color: token("muted") }}>
          {open ? "−" : "+"}
        </span>
      </UnstyledButton>
      {open && (
        <Stack id={id} gap={10} pb={14}>
          {children}
        </Stack>
      )}
    </Box>
  );
}

function Heading({ children }: { children: ReactNode }) {
  return (
    <Text component="h3" fz={15} fw={600} m={0}>
      {children}
    </Text>
  );
}

export function AssistantSteps({ address }: { address: string }) {
  const { t } = useTranslation();
  const label = usePermissionLabel();
  const { portfolios } = usePortfolio();
  // Preparing and changing settings are offered to who manages a portfolio. Someone with none yet
  // will manage the one they add.
  const viewer = portfolios.length > 0 && !portfolios.some((p) => p.role === "manage");
  const permissions: Permission[] = viewer
    ? ["read", "details"]
    : ["read", "details", "prepare", "settings"];
  const command = `claude mcp add --transport http --scope user tik ${address}`;
  return (
    <>
      <Text fz={14} c={token("muted")}>
        {t(viewer ? "settings.assistants.noteViewer" : "settings.assistants.note")}
      </Text>
      <Stack gap={6}>
        <span style={{ fontSize: 14, fontWeight: 500 }}>{t("settings.assistants.address")}</span>
        <CopyLine code text={address} what={t("settings.assistants.address")} />
      </Stack>
      <Stack gap={4}>
        <Heading>{t("settings.assistants.steps.title")}</Heading>
        <Box>
          {ASSISTANTS.map(({ id, before, after, notes }) => {
            const say = (key: string) => t(`settings.assistants.steps.${id}.${key}`);
            return (
              <Fold key={id} title={say("name")}>
                {id === "claudeCode" && (
                  <CopyLine code text={command} what={t("settings.assistants.steps.command")} />
                )}
                <ol style={{ margin: 0, paddingInlineStart: 20, fontSize: 15, lineHeight: 1.6 }}>
                  {before.map((key) => (
                    <li key={key}>{say(key)}</li>
                  ))}
                  <li>
                    {t(`settings.assistants.steps.${viewer ? "allowViewer" : "allow"}`, {
                      prepare: label("prepare"),
                    })}
                  </li>
                  {after.map((key) => (
                    <li key={key}>{say(key)}</li>
                  ))}
                </ol>
                {notes.map((key) => (
                  <Text key={key} fz={14} c={token("muted")}>
                    {say(key)}
                  </Text>
                ))}
                <Text fz={14} c={token("muted")}>
                  {t("settings.assistants.steps.changes")}{" "}
                  <Anchor href={HELP[id]} target="_blank" rel="noopener noreferrer" fz={14}>
                    {say("help")}
                  </Anchor>
                </Text>
              </Fold>
            );
          })}
          <Fold title={t("settings.assistants.steps.permissions")}>
            {permissions.map((permission) => (
              <Stack key={permission} gap={2}>
                <Text fz={15} fw={500}>
                  {label(permission)}
                </Text>
                <PermissionLine permission={permission} />
              </Stack>
            ))}
          </Fold>
        </Box>
      </Stack>
      <Stack gap={8}>
        <Heading>{t("settings.assistants.try.title")}</Heading>
        {REQUESTS.filter(({ needs }) => permissions.includes(needs)).map(({ id, needs }) => {
          const text = t(`settings.assistants.try.${id}`);
          return (
            <Stack key={id} gap={4}>
              <CopyLine text={text} what={text} />
              {needs !== "read" && (
                <Text fz={13} c={token("muted")}>
                  {t(`settings.assistants.try.${id}Needs`, { permission: label(needs) })}
                </Text>
              )}
            </Stack>
          );
        })}
      </Stack>
    </>
  );
}

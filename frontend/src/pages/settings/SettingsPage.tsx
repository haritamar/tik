import {
  Anchor,
  Box,
  NativeSelect,
  Stack,
  Switch,
  Text,
  TextInput,
  UnstyledButton,
  useMantineColorScheme,
} from "@mantine/core";
import { type ReactNode, useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { IraBadge } from "../../analytics/IraBadge";
import { groupsIn } from "../../analytics/scopes";
import { ApiFailure } from "../../api/client";
import { MyFeedbackSection } from "../../feedback/MyFeedback";
import { LANGUAGES } from "../../i18n";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate } from "../../lib/format";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { NotificationsSection } from "../../push/NotificationsSection";
import { useInstallablePhone } from "../../shell/install";
import { InstallSteps } from "../../shell/InstallBanner";
import { token } from "../../theme/theme";
import { Card, CardSkeleton, CardTitle, ErrorState } from "../common";
import {
  type Account,
  jobActive,
  useAccounts,
  usePortfolioScope,
  useRebuildNotes,
} from "../dataPage/dataApi";
import { RebuildNotesList } from "../dataPage/RebuildNotes";
import { ActionButton, errorCode, Note, SectionTitle } from "../dataPage/ui";
import { groupHelpKey } from "../GroupHelp";
import { PageTitle } from "../Page";
import { AssistantsSection } from "./AssistantsSection";
import { MembersSection } from "./MembersSection";
import { PeopleSection } from "./PeopleSection";
import {
  type KeySource,
  type KeyStatus,
  useAppSettings,
  useIsAdmin,
  useIsSignedInUser,
  useKeys,
  useRebuild,
  useRemoveKeys,
  useSaveKeys,
  useUpdateAccount,
} from "./settingsApi";
import { SignOutSection } from "./SignOutSection";

// Settings (User interface: Settings): the display (the user's language, this browser's
// theme), the portfolio's accounts, who may open it (hosted only: locally the section isn't
// there), and the app's own settings, read only for now. A viewer sees the accounts and the
// members without the controls that change them.

const THEMES = ["light", "dark", "auto"] as const;
/** The reports a person downloads; an API source is fetched, so its cadence isn't theirs. */
const CADENCES = ["monthly", "quarterly", "yearly"] as const;
const FETCHED = new Set(["kraken", "ibkr"]);

function SectionHead({ id, title, note }: { id: string; title: string; note?: ReactNode }) {
  return (
    <Stack gap={4}>
      <CardTitle id={id}>{title}</CardTitle>
      {note && (
        <Text fz={14} c={token("muted")}>
          {note}
        </Text>
      )}
    </Stack>
  );
}

/** A row of buttons, one pressed: a small choice made at once. */
function Choice<T extends string>({
  labelId,
  label,
  options,
  value,
  onPick,
}: {
  labelId: string;
  label: string;
  options: readonly { value: T; label: string; lang?: string }[];
  value: T;
  onPick: (value: T) => void;
}) {
  return (
    <Box
      role="group"
      aria-labelledby={labelId}
      style={{ display: "flex", flexDirection: "column", gap: 6 }}
    >
      <span id={labelId} style={{ fontSize: 14, fontWeight: 500 }}>
        {label}
      </span>
      <Box
        style={{
          display: "inline-flex",
          flexWrap: "wrap",
          gap: 4,
          background: token("soft"),
          padding: 4,
          borderRadius: 12,
          alignSelf: "flex-start",
        }}
      >
        {options.map((o) => {
          const on = o.value === value;
          return (
            <UnstyledButton
              key={o.value}
              aria-pressed={on}
              lang={o.lang}
              onClick={() => {
                onPick(o.value);
              }}
              style={{
                minHeight: 40,
                padding: "6px 14px",
                borderRadius: 9,
                fontSize: 14,
                background: on ? token("card") : "transparent",
                color: on ? token("text") : token("muted"),
                fontWeight: on ? 600 : 400,
              }}
            >
              {o.label}
            </UnstyledButton>
          );
        })}
      </Box>
    </Box>
  );
}

function DisplaySection() {
  const { t } = useTranslation();
  const { language, setLanguage } = useLanguage();
  const { colorScheme, setColorScheme } = useMantineColorScheme();
  return (
    <Card fb="display-settings" aria-labelledby="settings-display">
      <SectionHead
        id="settings-display"
        title={t("settings.display")}
        note={t("settings.displayNote")}
      />
      <Box style={{ display: "flex", flexWrap: "wrap", gap: "16px 32px" }}>
        <Choice
          labelId="settings-language"
          label={t("settings.language")}
          options={LANGUAGES.map((code) => ({
            value: code,
            label: t(`settings.languages.${code}`),
            lang: code,
          }))}
          value={language}
          onPick={setLanguage}
        />
        <Stack gap={4}>
          <Choice
            labelId="settings-theme"
            label={t("settings.theme")}
            options={THEMES.map((id) => ({ value: id, label: t(`settings.themes.${id}`) }))}
            value={colorScheme}
            onPick={setColorScheme}
          />
          {colorScheme === "auto" && (
            <Text fz={13} c={token("muted")}>
              {t("settings.autoNote")}
            </Text>
          )}
        </Stack>
      </Box>
    </Card>
  );
}

/** Adding tik to the home screen: in a phone's browser only, also after the banner's "Not now". */
function InstallSection() {
  const { t } = useTranslation();
  const phone = useInstallablePhone();
  if (phone === null) return null;
  return (
    <Card fb="install-settings" aria-labelledby="settings-install">
      <SectionHead id="settings-install" title={t("install.title")} note={t("install.note")} />
      <InstallSteps phone={phone} />
    </Card>
  );
}

function LinkButton({
  children,
  onClick,
  label,
  disabled = false,
}: {
  children: ReactNode;
  onClick: () => void;
  label?: string;
  disabled?: boolean;
}) {
  return (
    <UnstyledButton
      onClick={onClick}
      aria-label={label}
      disabled={disabled}
      style={{
        opacity: disabled ? 0.55 : 1,
        color: token("link"),
        fontSize: 14,
        minHeight: 32,
        padding: "0 4px",
        textDecoration: "underline",
      }}
    >
      {children}
    </UnstyledButton>
  );
}

function AccountRow({ account, canManage }: { account: Account; canManage: boolean }) {
  const { t } = useTranslation();
  const update = useUpdateAccount();
  const [draft, setDraft] = useState<string | null>(null);
  const [cadenceOpen, setCadenceOpen] = useState(false);
  // The field that appears takes the focus from the button that opened it.
  const nameField = useRef<HTMLInputElement>(null);
  const cadenceField = useRef<HTMLSelectElement>(null);
  const editing = draft !== null;
  useEffect(() => {
    if (editing) nameField.current?.focus();
  }, [editing]);
  useEffect(() => {
    if (cadenceOpen) cadenceField.current?.focus();
  }, [cadenceOpen]);
  const name = account.display_name;
  const save = (patch: Parameters<typeof update.mutate>[0]["patch"], after?: () => void) => {
    update.mutate({ id: account.id, patch }, { onSuccess: () => after?.() });
  };
  const fetched = FETCHED.has(account.institution);
  // One change at a time per account: the controls wait while a save is in flight.
  const busy = update.isPending;
  const cadenceText = t(`data.cadence.${account.cadence}`);

  return (
    <li
      data-fb="account-row"
      style={{
        borderTop: `1px solid ${token("soft")}`,
        padding: "14px 0",
        display: "flex",
        flexDirection: "column",
        gap: 10,
      }}
    >
      {draft !== null ? (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            const next = draft.trim();
            if (!next || next === name) {
              setDraft(null);
              return;
            }
            save({ display_name: next }, () => {
              setDraft(null);
            });
          }}
          style={{ display: "flex", flexWrap: "wrap", gap: 8, alignItems: "flex-end" }}
        >
          <TextInput
            aria-label={t("settings.newName", { name })}
            value={draft}
            onChange={(e) => {
              setDraft(e.currentTarget.value);
            }}
            ref={nameField}
            style={{ flex: "1 1 220px" }}
          />
          <ActionButton primary type="submit" loading={update.isPending}>
            {t("settings.save")}
          </ActionButton>
          <ActionButton
            onClick={() => {
              setDraft(null);
            }}
          >
            {t("settings.cancel")}
          </ActionButton>
        </form>
      ) : (
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 10, alignItems: "center" }}>
          <Box
            style={{
              display: "flex",
              flexDirection: "column",
              gap: 2,
              flex: "1 1 200px",
              minWidth: 0,
            }}
          >
            <span style={{ fontWeight: 600 }}>
              <bdi>{name}</bdi>
            </span>
            <span style={{ fontSize: 13, color: token("muted") }}>
              {t(`data.institutions.${account.institution}`)} ·{" "}
              {t(`data.kinds.${account.account_kind}`)}
              {account.is_ira && <IraBadge />}
            </span>
          </Box>
          {canManage && (
            <ActionButton
              aria-label={t("settings.renameLabel", { name })}
              onClick={() => {
                setDraft(name);
              }}
            >
              {t("settings.rename")}
            </ActionButton>
          )}
        </Box>
      )}

      {/* No report is expected of a property. */}
      {account.account_kind !== "property" && (
        <Box
          style={{
            display: "flex",
            flexWrap: "wrap",
            gap: "6px 10px",
            alignItems: "center",
            fontSize: 14,
          }}
        >
          {cadenceOpen ? (
            <>
              <NativeSelect
                aria-label={t("settings.cadenceLabel", { name })}
                value={account.cadence}
                onChange={(e) => {
                  save({ report_cadence: e.currentTarget.value as (typeof CADENCES)[number] });
                }}
                data={CADENCES.map((c) => ({ value: c, label: t(`data.cadence.${c}`) }))}
                disabled={busy}
                ref={cadenceField}
              />
              <ActionButton
                onClick={() => {
                  setCadenceOpen(false);
                }}
              >
                {t("settings.done")}
              </ActionButton>
            </>
          ) : (
            <span>
              {t("settings.cadence")}: <strong style={{ fontWeight: 600 }}>{cadenceText}</strong> ·{" "}
              <span style={{ color: token("muted") }}>
                {t(account.cadence_is_default ? "settings.cadenceDetected" : "settings.cadenceSet")}
              </span>
            </span>
          )}
          {canManage && !cadenceOpen && !fetched && (
            <LinkButton
              disabled={busy}
              label={t("settings.changeLabel", { name })}
              onClick={() => {
                setCadenceOpen(true);
              }}
            >
              {t("settings.change")}
            </LinkButton>
          )}
          {canManage && !account.cadence_is_default && (
            <LinkButton
              disabled={busy}
              label={t("settings.cadenceResetLabel", { name })}
              onClick={() => {
                save({ report_cadence: null }, () => {
                  setCadenceOpen(false);
                });
              }}
            >
              {t("settings.cadenceReset")}
            </LinkButton>
          )}
        </Box>
      )}

      <Box
        style={{
          display: "flex",
          flexWrap: "wrap",
          gap: "6px 10px",
          alignItems: "center",
          fontSize: 14,
        }}
      >
        {canManage ? (
          <NativeSelect
            label={t("settings.group")}
            aria-label={t("settings.groupLabel", { name })}
            value={account.group}
            onChange={(e) => {
              save({ portfolio_group: e.currentTarget.value as Account["group"] });
            }}
            data={groupsIn(
              [account],
              account.account_kind === "property" ? "real_estate" : undefined,
            ).map((g) => ({ value: g, label: t(`settings.groups.${g}`) }))}
            disabled={busy}
            description={t(groupHelpKey(account.group))}
            styles={{
              root: { display: "flex", flexDirection: "column", gap: 4 },
              label: { fontWeight: 400 },
              description: { fontSize: 13 },
            }}
          />
        ) : (
          <span>
            {t("settings.group")}:{" "}
            <strong style={{ fontWeight: 600 }}>{t(`settings.groups.${account.group}`)}</strong>
          </span>
        )}
        <span style={{ color: token("muted") }}>
          {t(account.group_is_default ? "settings.groupDefault" : "settings.groupSet")}
        </span>
        {canManage && !account.group_is_default && (
          <LinkButton
            disabled={busy}
            label={t("settings.groupResetLabel", { name })}
            onClick={() => {
              save({ portfolio_group: null });
            }}
          >
            {t("settings.groupReset")}
          </LinkButton>
        )}
      </Box>

      {account.auto_save_fetches !== null &&
        (canManage ? (
          <Switch
            label={t("settings.autoSave")}
            aria-label={t("settings.autoSaveLabel", { name })}
            description={t("settings.autoSaveNote")}
            checked={account.auto_save_fetches}
            disabled={busy}
            onChange={(e) => {
              save({ auto_save_fetches: e.currentTarget.checked });
            }}
          />
        ) : (
          <span style={{ fontSize: 14 }}>
            {t("settings.autoSave")}:{" "}
            <strong style={{ fontWeight: 600 }}>
              {t(account.auto_save_fetches ? "settings.autoSaveOn" : "settings.autoSaveOff")}
            </strong>
          </span>
        ))}

      {update.isError && (
        <Note tone="loss" role="alert">
          {t(`data.errors.${errorCode(update.error)}`, { defaultValue: t("data.errors.unknown") })}
        </Note>
      )}
    </li>
  );
}

function AccountsSection() {
  const { t } = useTranslation();
  const { current, isLoading, isError, retry } = usePortfolio();
  const { canManage } = usePortfolioScope();
  const accounts = useAccounts();
  let body: ReactNode;
  if (isLoading) body = <CardSkeleton lines={4} />;
  else if (isError) body = <ErrorState retry={retry} />;
  else if (!current)
    body = (
      <Stack gap={6}>
        <Text>{t("home.noPortfolio")}</Text>
        <Anchor href="#/data" c={token("link")}>
          {t("settings.toData")}
        </Anchor>
      </Stack>
    );
  else if (accounts.isPending) body = <CardSkeleton lines={4} />;
  else if (accounts.isError) body = <ErrorState retry={() => void accounts.refetch()} />;
  else if (accounts.data.length === 0)
    body = (
      <Stack gap={6}>
        <Text c={token("muted")}>{t("settings.noAccounts")}</Text>
        <Anchor href="#/data" c={token("link")}>
          {t("settings.toData")}
        </Anchor>
      </Stack>
    );
  else
    body = (
      <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
        {accounts.data.map((a) => (
          <AccountRow key={a.id} account={a} canManage={canManage} />
        ))}
      </ul>
    );
  return (
    <Card fb="accounts-settings" aria-labelledby="settings-accounts">
      <SectionHead
        id="settings-accounts"
        title={t("settings.accounts")}
        note={t("settings.accountsNote")}
      />
      {current && !canManage && (
        <Note tone="soft">{t(current.is_demo ? "demo.readOnly" : "settings.viewerNote")}</Note>
      )}
      {body}
    </Card>
  );
}

function AdvancedSection() {
  const { t } = useTranslation();
  const settings = useAppSettings();
  let body: ReactNode;
  if (settings.isPending) body = <CardSkeleton lines={3} />;
  else if (settings.isError) body = <ErrorState retry={() => void settings.refetch()} />;
  else {
    const s = settings.data;
    const facts: [string, ReactNode][] = [
      [
        t("settings.cpi"),
        t(`settings.cpiConventions.${s.cpi_convention}`, { defaultValue: s.cpi_convention }),
      ],
      ...(s.data_dir
        ? ([[t("settings.dataDir"), <bdi dir="ltr">{s.data_dir}</bdi>]] as [string, ReactNode][])
        : []),
      [t("settings.access"), t(s.read_only ? "settings.readOnly" : "settings.readWrite")],
      [t("settings.version"), <bdi>{s.version}</bdi>],
    ];
    body = (
      <dl style={{ margin: 0, display: "flex", flexDirection: "column", gap: 10, fontSize: 14 }}>
        {facts.map(([label, value]) => (
          <div key={label} style={{ display: "flex", flexWrap: "wrap", gap: "2px 12px" }}>
            <dt style={{ color: token("muted"), minWidth: 180 }}>{label}</dt>
            <dd style={{ margin: 0, overflowWrap: "anywhere", minWidth: 0 }}>{value}</dd>
          </div>
        ))}
      </dl>
    );
  }
  return (
    <Card fb="advanced-settings" aria-labelledby="settings-advanced">
      <SectionHead
        id="settings-advanced"
        title={t("settings.advanced")}
        note={t("settings.advancedNote")}
      />
      {body}
      <Text fz={13} c={token("muted")}>
        {t("settings.coming")}
      </Text>
    </Card>
  );
}

const MAX_PROBLEMS = 5;
const REBUILD_COUNTS = [
  ["imports", "imports_replayed"],
  ["maya", "maya_files"],
  ["kept", "answers_reapplied"],
  ["dropped", "answers_dropped"],
  ["merged", "securities_merged"],
  ["leftOut", "corrections_left_out"],
  ["held", "held_kept"],
] as const;

/** What to look at before a rebuild (Data shows it too): nothing when there is nothing to say. */
function BeforeRebuild() {
  const { t } = useTranslation();
  const notes = useRebuildNotes();
  if (notes.isError) return <ErrorState retry={() => void notes.refetch()} />;
  // Said to be on its way: the button works meanwhile, and the list may take a while.
  if (notes.isPending) return <CardSkeleton lines={1} />;
  if (notes.data.length === 0) return null;
  return (
    <Stack component="section" gap={8} aria-labelledby="settings-rebuild-before">
      <SectionTitle
        id="settings-rebuild-before"
        order={3}
        title={t("settings.rebuild.before")}
        note={t("settings.rebuild.beforeNote")}
      />
      <RebuildNotesList notes={notes.data} />
    </Stack>
  );
}

function RebuildSection() {
  const { t } = useTranslation();
  // Not promised until it is known: on Postgres a rebuild takes no backup.
  const backup = useAppSettings().data?.rebuild_backup === true;
  const rebuild = useRebuild();
  const [confirming, setConfirming] = useState(false);
  const job = rebuild.job;
  const active = rebuild.running || jobActive(job ?? undefined);
  const progress = active ? job?.rebuild_progress : null;
  const failed = !active && job?.status === "failed";
  const counts = !active && job?.status === "succeeded" ? job.rebuild : null;
  const startError = rebuild.startError;
  const problems = failed ? (job.problems ?? []) : [];
  const failure =
    job?.error_code === "rebuild_refused"
      ? "refused"
      : job?.error_code === "interrupted"
        ? "interrupted"
        : "failed";
  return (
    <Card fb="rebuild-settings" aria-labelledby="settings-rebuild">
      <SectionHead
        id="settings-rebuild"
        title={t("settings.rebuild.title")}
        note={t(backup ? "settings.rebuild.noteBackup" : "settings.rebuild.note")}
      />
      <BeforeRebuild />
      {confirming && !active ? (
        <Note tone="soft" role="alert">
          <Stack gap={10}>
            <span>{t("settings.rebuild.confirm")}</span>
            <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
              <ActionButton
                primary
                onClick={() => {
                  setConfirming(false);
                  rebuild.start();
                }}
              >
                {t("settings.rebuild.confirmYes")}
              </ActionButton>
              <ActionButton
                onClick={() => {
                  setConfirming(false);
                }}
              >
                {t("settings.cancel")}
              </ActionButton>
            </Box>
          </Stack>
        </Note>
      ) : (
        <Box style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: 12 }}>
          <ActionButton
            primary
            loading={active}
            onClick={() => {
              setConfirming(true);
            }}
          >
            {active ? t("settings.rebuild.running") : t("settings.rebuild.button")}
          </ActionButton>
          {active && (
            <Text fz={14} c={token("muted")} role="status">
              {t("settings.rebuild.active")}
            </Text>
          )}
          {/* Outside the status above: a screen reader isn't told of every step. */}
          {progress && (
            <Text fz={14} c={token("muted")}>
              {progress.done < progress.total
                ? t("settings.rebuild.progress", { done: progress.done, count: progress.total })
                : t("settings.rebuild.finishing")}
            </Text>
          )}
        </Box>
      )}
      {startError !== null && (
        <Note tone="loss" role="alert">
          {t(`data.errors.${errorCode(startError)}`, { defaultValue: t("data.errors.unknown") })}
        </Note>
      )}
      {failed && (
        <Note tone="loss" role="alert">
          <Stack gap={4}>
            <span>{t(`settings.rebuild.${failure}`)}</span>
            {problems.slice(0, MAX_PROBLEMS).map((p, i) => (
              <span key={i}>
                {t(`settings.rebuild.problems.${p.code}`, {
                  file: p.file ?? "",
                  defaultValue: t("settings.rebuild.problems.other"),
                })}
              </span>
            ))}
            {problems.length > MAX_PROBLEMS && (
              <span>
                {t("settings.rebuild.problems.more", { count: problems.length - MAX_PROBLEMS })}
              </span>
            )}
            {problems.length > 0 && (
              <Anchor href="#/data" c={token("link")}>
                {t("settings.rebuild.toData")}
              </Anchor>
            )}
          </Stack>
        </Note>
      )}
      {counts && (
        <Stack gap={4} role="status">
          <Text fw={600}>{t("settings.rebuild.done")}</Text>
          <ul style={{ margin: 0, paddingInlineStart: 20, fontSize: 14 }}>
            {REBUILD_COUNTS.map(([key, field]) =>
              counts[field] > 0 || key === "kept" ? (
                <li key={key}>{t(`settings.rebuild.${key}`, { count: counts[field] })}</li>
              ) : null,
            )}
          </ul>
        </Stack>
      )}
    </Card>
  );
}

/** The fields each source's keys have, in the order they are asked for. */
const KEY_FIELDS = {
  kraken: ["api_key", "private_key"],
  ibkr: ["flex_token", "query_id"],
} as const;

function KeysForm({ kind, onDone }: { kind: KeySource; onDone: () => void }) {
  const { t } = useTranslation();
  const save = useSaveKeys();
  const [values, setValues] = useState<Record<string, string>>({});
  const failure = save.error;
  const code = failure ? errorCode(failure) : null;
  const field =
    failure instanceof ApiFailure && typeof failure.details.field === "string"
      ? failure.details.field
      : "";
  return (
    <form
      onSubmit={(e) => {
        e.preventDefault();
        save.mutate({ kind, body: values }, { onSuccess: onDone });
      }}
    >
      <Stack gap={10}>
        <Text fz={14} c={token("muted")}>
          {t(`settings.connections.help.${kind}`)}
        </Text>
        {KEY_FIELDS[kind].map((name) => (
          <TextInput
            key={name}
            type="password"
            autoComplete="new-password"
            data-1p-ignore
            data-lpignore="true"
            label={t(`settings.connections.fields.${name}`)}
            value={values[name] ?? ""}
            onChange={(e) => {
              const next = e.currentTarget.value;
              setValues((v) => ({ ...v, [name]: next }));
            }}
            error={field === name}
            styles={{ input: { direction: "ltr" } }}
          />
        ))}
        {code !== null && (
          <Note tone="loss" role="alert">
            {code === "invalid_keys"
              ? t("settings.connections.errors.invalid_keys", {
                  field: t(`settings.connections.fields.${field}`, { defaultValue: field }),
                })
              : t(`settings.connections.errors.${code}`, {
                  defaultValue: t("settings.connections.errors.unknown"),
                })}
          </Note>
        )}
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
          <ActionButton primary type="submit" loading={save.isPending}>
            {t("settings.connections.save")}
          </ActionButton>
          <ActionButton onClick={onDone}>{t("settings.connections.cancel")}</ActionButton>
        </Box>
      </Stack>
    </form>
  );
}

function KeysRow({ status }: { status: KeyStatus }) {
  const { t } = useTranslation();
  const remove = useRemoveKeys();
  const [mode, setMode] = useState<"idle" | "edit" | "remove">("idle");
  const source = t(`settings.connections.sources.${status.kind}`);
  return (
    <Stack gap={8} data-fb="keys">
      <Box style={{ display: "flex", flexWrap: "wrap", alignItems: "baseline", gap: "4px 12px" }}>
        <Text fw={600}>{source}</Text>
        <Text fz={14} c={token("muted")}>
          {status.set
            ? status.readable
              ? t("settings.connections.set")
              : t("settings.connections.unreadable")
            : t("settings.connections.notSet")}
          {status.set && status.updated_at !== null && (
            <>
              {" · "}
              {t("settings.connections.savedOn", {
                date: formatDate(status.updated_at.slice(0, 10)),
              })}
            </>
          )}
        </Text>
      </Box>
      {mode === "edit" && (
        <KeysForm
          kind={status.kind}
          onDone={() => {
            setMode("idle");
          }}
        />
      )}
      {mode === "remove" && (
        <Note tone="soft" role="alert">
          <Stack gap={10}>
            <span>{t("settings.connections.removeConfirm", { source })}</span>
            <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
              <ActionButton
                primary
                loading={remove.isPending}
                onClick={() => {
                  remove.mutate(status.kind, {
                    onSuccess: () => {
                      setMode("idle");
                    },
                  });
                }}
              >
                {t("settings.connections.remove")}
              </ActionButton>
              <ActionButton
                onClick={() => {
                  setMode("idle");
                }}
              >
                {t("settings.connections.cancel")}
              </ActionButton>
            </Box>
          </Stack>
        </Note>
      )}
      {mode === "idle" && (
        <Box style={{ display: "flex", flexWrap: "wrap", gap: 8 }}>
          <ActionButton
            onClick={() => {
              setMode("edit");
            }}
            aria-label={`${status.set ? t("settings.connections.replace") : t("settings.connections.add")}: ${source}`}
          >
            {status.set ? t("settings.connections.replace") : t("settings.connections.add")}
          </ActionButton>
          {status.set && (
            <ActionButton
              onClick={() => {
                setMode("remove");
              }}
              aria-label={`${t("settings.connections.remove")}: ${source}`}
            >
              {t("settings.connections.remove")}
            </ActionButton>
          )}
        </Box>
      )}
    </Stack>
  );
}

/**
 * The user's own broker keys, for fetching reports (hosted only; locally they are in `.env`).
 * Saved encrypted, never shown again.
 */
function ConnectionsSection() {
  const { t } = useTranslation();
  const keys = useKeys(true);
  return (
    <Card fb="connections-settings" aria-labelledby="settings-connections">
      <SectionHead
        id="settings-connections"
        title={t("settings.connections.title")}
        note={t("settings.connections.note")}
      />
      {keys.isPending ? (
        <CardSkeleton />
      ) : keys.isError ? (
        <ErrorState retry={() => void keys.refetch()} />
      ) : (
        <Stack gap={18}>
          {keys.data.map((status) => (
            <KeysRow key={status.kind} status={status} />
          ))}
        </Stack>
      )}
    </Card>
  );
}

export function SettingsPage() {
  const { t } = useTranslation();
  const { current } = usePortfolio();
  const { canManage } = usePortfolioScope();
  const admin = useIsAdmin();
  const signedIn = useIsSignedInUser();
  return (
    <Stack gap={20} data-fb="settings">
      <PageTitle>{t("settings.title")}</PageTitle>
      <DisplaySection />
      {/* High up: the notice about waiting requests leads here. */}
      {admin && signedIn && <PeopleSection />}
      {signedIn && <NotificationsSection />}
      <InstallSection />
      {/* Keyed by the portfolio: a rename half typed never carries over to another one. */}
      <AccountsSection key={current?.id ?? "none"} />
      {signedIn && <ConnectionsSection />}
      {signedIn && <AssistantsSection />}
      {/* Keyed too: a half typed email never carries over to another portfolio. */}
      <MembersSection key={`members-${String(current?.id ?? "none")}`} />
      <MyFeedbackSection />
      {signedIn && <SignOutSection />}
      <AdvancedSection />
      {/* Keyed by the portfolio, like the accounts: a confirm half answered doesn't carry over. */}
      {admin && canManage && <RebuildSection key={`rebuild-${String(current?.id ?? "none")}`} />}
    </Stack>
  );
}

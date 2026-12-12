import { Anchor, Group, Stack, Text, TextInput } from "@mantine/core";
import type { TFunction } from "i18next";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { EstimatedMark } from "../../analytics/EstimatedHistory";
import { type Lens, type Scope, type TagReturn, useReturnsByTag } from "../../analytics/queries";
import { formatRate, rateColor } from "../../analytics/rates";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney } from "../../lib/format";
import { Isolated } from "../../lib/Isolated";
import { useSettled } from "../../lib/useSettled";
import { token } from "../../theme/theme";
import { Card, CardSkeleton, CardTitle, EmptyState, ErrorState } from "../common";
import { usePortfolioScope } from "../dataPage/dataApi";
import { NoteText } from "../dataPage/Notice";
import { ActionButton, Note } from "../dataPage/ui";
import { measure } from "./shape";
import { type Tag, useTagEdits, useTags } from "./tagsApi";
import { tagError } from "./TagsSection";

function TagRow({ tag }: { tag: Tag }) {
  const { t } = useTranslation();
  const { rename, remove } = useTagEdits();
  const [name, setName] = useState(tag.name);
  const [confirming, setConfirming] = useState(false);
  const error = rename.error ?? remove.error;
  const busy = rename.isPending || remove.isPending;
  return (
    <li style={{ display: "flex", flexDirection: "column", gap: 6 }}>
      <form
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
          if (name.trim() && name.trim() !== tag.name && !busy)
            rename.mutate({ id: tag.id, name: name.trim() });
        }}
      >
        <Group gap={8} align="flex-end" wrap="wrap">
          <TextInput
            aria-label={t("tags.renameLabel", { name: tag.name })}
            value={name}
            maxLength={50}
            onChange={(e) => {
              setName(e.currentTarget.value);
              rename.reset();
            }}
            style={{ flex: "1 1 180px" }}
          />
          <ActionButton
            type="submit"
            disabled={busy || !name.trim() || name.trim() === tag.name}
            loading={rename.isPending}
          >
            {t("tags.rename")}
          </ActionButton>
          {confirming ? (
            <>
              <ActionButton
                disabled={busy}
                loading={remove.isPending}
                onClick={() => {
                  remove.mutate(tag.id);
                }}
              >
                {t("tags.confirmDelete", { name: tag.name })}
              </ActionButton>
              <ActionButton
                onClick={() => {
                  setConfirming(false);
                }}
              >
                {t("security.cancel")}
              </ActionButton>
            </>
          ) : (
            <ActionButton
              disabled={busy}
              onClick={() => {
                setConfirming(true);
              }}
            >
              {t("tags.delete", { name: tag.name })}
            </ActionButton>
          )}
        </Group>
      </form>
      {error && (
        <Note tone="loss" role="alert">
          {tagError(error, t)}
        </Note>
      )}
    </li>
  );
}

/** Rename or delete the portfolio's tags (a manager only; tags are put on securities in their
 * drawer). */
function TagManager() {
  const { t } = useTranslation();
  const tags = useTags();
  if (tags.isPending) return <CardSkeleton lines={2} />;
  if (tags.isError) return <ErrorState retry={() => void tags.refetch()} />;
  if (tags.data.length === 0) return null;
  return (
    <Stack gap={8} px={20}>
      <Text fz={13} c={token("muted")}>
        {t("tags.manageNote")}
      </Text>
      <ul style={{ listStyle: "none", margin: 0, padding: 0, display: "grid", gap: 10 }}>
        {tags.data.map((x) => (
          <TagRow key={`${String(x.id)}-${x.name}`} tag={x} />
        ))}
      </ul>
    </Stack>
  );
}

function rowName(row: TagReturn, t: TFunction): string {
  if (row.kind === "untagged") return t("tags.untagged");
  if (row.kind === "cash") return t("tags.cash");
  return row.name;
}

/** Each tag's value and return across the accounts, then what no tag covers. */
export function TagTable({
  lens,
  scope,
  real,
  start = null,
}: {
  lens: Lens;
  scope: Scope;
  real: boolean;
  start?: string | null;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const { canManage } = usePortfolioScope();
  const tags = useTags();
  const returns = useReturnsByTag(lens, scope, (tags.data?.length ?? 0) > 0, start);
  // A new period keeps the previous one's figures up, dimmed, until its own arrive (old#287).
  const stale = returns.isPlaceholderData;
  const shownStart = useSettled(start, !stale);
  const [managing, setManaging] = useState(false);
  let body;
  if (tags.isPending) body = <CardSkeleton lines={3} />;
  else if (tags.isError) body = <ErrorState retry={() => void tags.refetch()} />;
  else if (tags.data.length === 0) body = <EmptyState>{t("tags.empty")}</EmptyState>;
  else if (returns.isPending) body = <CardSkeleton lines={3} />;
  else if (returns.isError) body = <ErrorState retry={() => void returns.refetch()} />;
  else {
    const rows = returns.data.tags ?? [];
    const problems = returns.data.problems;
    const notes = (
      <Stack gap={6} px={20}>
        {problems.length > 0 && (
          <Text fz={14} c={token("warn")}>
            {t("analytics.problems", { count: problems.length })}{" "}
            <Anchor href="#/data" c={token("link")} fz={14} fw={600}>
              {t("analytics.toData")}
            </Anchor>
          </Text>
        )}
        {problems.map((p) => (
          <Text key={`${p.code}:${JSON.stringify(p.params)}`} fz={13} c={token("muted")}>
            <NoteText note={p} />
          </Text>
        ))}
      </Stack>
    );
    body =
      rows.length > 0 ? (
        <>
          {notes}
          <div style={{ overflowX: "auto" }}>
            <table style={{ width: "100%", borderCollapse: "collapse", fontSize: 15 }}>
              <thead>
                <tr style={{ color: token("muted"), fontSize: 13 }}>
                  <th
                    scope="col"
                    style={{ textAlign: "start", fontWeight: 500, padding: "8px 20px" }}
                  >
                    {t("tags.colName")}
                  </th>
                  <th
                    scope="col"
                    style={{ textAlign: "start", fontWeight: 500, padding: "8px 12px" }}
                  >
                    {t("tags.colValue")}
                  </th>
                  <th
                    scope="col"
                    style={{ textAlign: "start", fontWeight: 500, padding: "8px 12px" }}
                  >
                    {shownStart === null
                      ? t("tags.colReturn")
                      : t("tags.colReturnSince", { date: formatDate(shownStart) })}
                  </th>
                </tr>
              </thead>
              <tbody>
                {rows.map((row) => {
                  const rate = row.period ? measure(row.period, "mwr", real) : null;
                  return (
                    <tr
                      key={`${row.kind}-${String(row.tag_id)}`}
                      style={{ borderTop: `1px solid ${token("soft")}` }}
                    >
                      <th
                        scope="row"
                        style={{ textAlign: "start", fontWeight: 500, padding: "10px 20px" }}
                      >
                        <Isolated>{rowName(row, t)}</Isolated>
                      </th>
                      <td style={{ padding: "10px 12px" }}>
                        <Isolated>{formatMoney(row.value, lens.currency, language)}</Isolated>
                      </td>
                      <td style={{ padding: "10px 12px", fontWeight: 600, color: rateColor(rate) }}>
                        <Isolated>
                          {row.kind === "cash" ? "—" : formatRate(rate, language)}
                        </Isolated>{" "}
                        <EstimatedMark exactFrom={row.period?.exact_from} />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          <Stack gap={4} px={20}>
            <Text fz={13} c={token("muted")}>
              {t("tags.beforeFees")}
            </Text>
            {returns.data.overlap && (
              <Text fz={13} c={token("muted")}>
                {t("tags.overlap")}
              </Text>
            )}
            {rows.some((r) => r.kind === "cash") && (
              <Text fz={13} c={token("muted")}>
                {t("tags.cashNote")}
              </Text>
            )}
          </Stack>
        </>
      ) : (
        <>
          {notes}
          {problems.length === 0 && <EmptyState>{t("tags.noneHeld")}</EmptyState>}
        </>
      );
  }
  return (
    <Card fb="tags-table" padding="20px 8px 12px" aria-labelledby="returns-by-tag">
      <Group justify="space-between" gap={12} px={20}>
        <CardTitle id="returns-by-tag">{t("tags.byTag")}</CardTitle>
        {canManage && (
          <ActionButton
            onClick={() => {
              setManaging(!managing);
            }}
            aria-expanded={managing}
          >
            {managing ? t("tags.hideManage") : t("tags.manage")}
          </ActionButton>
        )}
      </Group>
      {managing && canManage && <TagManager />}
      <Stack
        gap={12}
        aria-busy={stale}
        data-fb="tags-figures"
        style={{ opacity: stale ? 0.55 : 1, transition: "opacity 120ms" }}
      >
        {body}
      </Stack>
    </Card>
  );
}

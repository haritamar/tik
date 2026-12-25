import { Checkbox, Stack, Text } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { ApiFailure } from "../../api/client";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney } from "../../lib/format";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { token } from "../../theme/theme";
import {
  type Removal,
  type SavedBatch,
  usePortfolioScope,
  useRemovalPreview,
  useRemoveRows,
  useSavedBatches,
} from "./dataApi";
import { isolate } from "./Questions";
import { ActionButton, ErrorNote, Note, Panel, SectionTitle } from "./ui";

// Rows added by assistants (docs/plan/21-connector-for-ai-assistants.md, "Staging rows", "After
// saving"): the batches a person approved, each with a way to remove its rows again, since a
// single wrong row can't be replaced by importing a better file. Every text an assistant sent is
// plain text, isolated from the direction around it.

const NUMBER = /^-?\d+(\.\d+)?$/;

function Said({ children }: { children: string }) {
  return (
    <bdi dir="auto" style={{ overflowWrap: "anywhere" }}>
      {children}
    </bdi>
  );
}

type LeftRow = Removal["left_elsewhere"][number];

/** The words of a batch's rows, or of a mortgage's document. */
const wordsOf = (batch: SavedBatch) =>
  batch.mortgage ? "data.addedMortgage.saved" : "data.added.saved";

const id = (r: LeftRow) => `${String(r.import_id)}:${String(r.number)}`;

/** The row, and for a conversion's row the conversion's other one: they go together. */
function together(removal: Removal, row: LeftRow): LeftRow[] {
  // With more than one conversion on the day, the first paid goes with the first received.
  const side = (action: string) =>
    removal.left_elsewhere.filter(
      (r) => r.import_id === row.import_id && r.day === row.day && r.action === action,
    );
  const out = side("conversion_out");
  const into = side("conversion_in");
  const at = Math.max(...[out, into].map((rows) => rows.findIndex((r) => id(r) === id(row))));
  return at < 0 ? [row] : [out[at], into[at]].filter((r) => r !== undefined);
}

/** The ticked rows after a change of one: of the rows that are the same as one of those removed,
 * only one stays ticked. */
function tick(
  removal: Removal,
  ticked: ReadonlySet<string>,
  row: LeftRow,
  on: boolean,
): ReadonlySet<string> {
  const next = new Set(ticked);
  const changed = together(removal, row);
  const taken = new Set(changed.map((r) => r.same_as));
  for (const r of on ? removal.left_elsewhere.filter((x) => taken.has(x.same_as)) : changed)
    for (const gone of together(removal, r)) next.delete(id(gone));
  if (on) for (const r of changed) if (r.may_add) next.add(id(r));
  return next;
}

/** The first row that may be added for each of those removed. */
function firstOfEach(removal: Removal): ReadonlySet<string> {
  let ticked: ReadonlySet<string> = new Set();
  for (const r of removal.left_elsewhere) {
    const there = removal.left_elsewhere.some((x) => x.same_as === r.same_as && ticked.has(id(x)));
    if (r.may_add && !there) ticked = tick(removal, ticked, r, true);
  }
  return ticked;
}

/** What removing the rows does, and the button that does it (once the person has seen it). */
function RemovalForm({
  batch,
  removal,
  remove,
  onDone,
  onCancel,
}: {
  batch: SavedBatch;
  removal: Removal;
  /** Kept by the card, so that "it changed" stays said when the answer is read again. */
  remove: ReturnType<typeof useRemoveRows>;
  onDone: () => void;
  onCancel: () => void;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  // Of the rows that are the same as one of these, one may be added: the first is ticked
  // beforehand. The person can untick it, or tick another in its place.
  const [ticked, setTicked] = useState<ReadonlySet<string>>(() => firstOfEach(removal));
  const adding = removal.left_elsewhere.filter((r) => r.may_add && ticked.has(id(r)));
  const changed = remove.error instanceof ApiFailure && remove.error.code === "preview_changed";
  return (
    <Stack
      gap={10}
      role="group"
      aria-label={t(`${wordsOf(batch)}.removeLabel`, { source: batch.source })}
    >
      <Text fz={15} fw={600}>
        {t(`${wordsOf(batch)}.confirm`, {
          count: removal.rows,
          first: formatDate(removal.first),
          last: formatDate(removal.last),
        })}
      </Text>
      {removal.needed_by.length > 0 && (
        <Note tone="warn">
          {t("data.added.saved.neededBy", {
            names: removal.needed_by
              .map((n) =>
                t("data.added.saved.neededByItem", { source: isolate(n.source), count: n.rows }),
              )
              .join(", "),
          })}
        </Note>
      )}
      {removal.left_elsewhere.map((r) => (
        <Stack key={id(r)} gap={4}>
          <Text fz={14}>
            {t("data.added.saved.leftElsewhere", {
              source: isolate(r.source),
              number: r.number,
              action: t([`data.added.action.${r.action}`, `data.propertyItems.${r.action}`], {
                defaultValue: r.action,
              }),
              amount: NUMBER.test(r.amount)
                ? formatMoney(r.amount, r.currency, language, { amount: "single" })
                : r.amount,
              day: formatDate(r.day),
            })}
          </Text>
          {r.may_add ? (
            <Checkbox
              label={t("data.added.saved.addBack")}
              checked={ticked.has(id(r))}
              disabled={remove.isPending}
              onChange={(e) => {
                setTicked(tick(removal, ticked, r, e.currentTarget.checked));
              }}
            />
          ) : (
            <Text fz={14} c={token("muted")}>
              {t("data.added.saved.cannotAdd")}
            </Text>
          )}
        </Stack>
      ))}
      {changed && (
        <Note tone="warn" role="alert">
          {t("data.added.saved.changed")}
        </Note>
      )}
      {!changed && <ErrorNote error={remove.error} />}
      <div style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
        <ActionButton
          primary
          color="red"
          loading={remove.isPending}
          onClick={() => {
            remove.mutate(
              {
                seen: removal.token,
                add_back: adding.map((r) => ({ import_id: r.import_id, number: r.number })),
              },
              { onSuccess: onDone },
            );
          }}
        >
          {t(`${wordsOf(batch)}.yes`, { count: removal.rows })}
        </ActionButton>
        <ActionButton disabled={remove.isPending} onClick={onCancel}>
          {t(`${wordsOf(batch)}.keep`)}
        </ActionButton>
      </div>
    </Stack>
  );
}

function BatchItem({
  batch,
  canRemove,
  onRemoved,
}: {
  batch: SavedBatch;
  canRemove: boolean;
  onRemoved: () => void;
}) {
  const { t } = useTranslation();
  const [asking, setAsking] = useState(false);
  const removal = useRemovalPreview(batch.id, asking);
  const remove = useRemoveRows(batch.id);
  return (
    <li
      data-fb="added-batch"
      style={{
        listStyle: "none",
        background: token("soft"),
        borderRadius: 14,
        padding: "12px 14px",
        display: "flex",
        flexDirection: "column",
        gap: 8,
      }}
    >
      <Stack gap={2}>
        <Text fw={600} fz={15}>
          <Said>{batch.source}</Said>
        </Text>
        <Text fz={14} c={token("muted")}>
          {t("data.added.saved.account", { account: batch.account_name })}
          {" · "}
          {batch.assistant === null ? (
            t("data.added.preparedByAnon")
          ) : (
            <Said>{t("data.added.preparedBy", { assistant: batch.assistant })}</Said>
          )}
          {" · "}
          {t("data.added.saved.sent", { date: formatDate(batch.sent_at.slice(0, 10)) })}
        </Text>
        <Text fz={14} c={token("muted")}>
          {batch.mortgage
            ? t("data.addedMortgage.saved.what")
            : t("data.added.saved.rows", { count: batch.rows })}
          {" · "}
          <bdi>
            {t("data.added.saved.days", {
              first: formatDate(batch.first),
              last: formatDate(batch.last),
            })}
          </bdi>
        </Text>
      </Stack>
      {canRemove &&
        (!asking ? (
          <div>
            <ActionButton
              aria-label={t(`${wordsOf(batch)}.removeLabel`, { source: batch.source })}
              onClick={() => {
                setAsking(true);
              }}
            >
              {t(`${wordsOf(batch)}.remove`)}
            </ActionButton>
          </div>
        ) : removal.isPending ? (
          <Text fz={14} c={token("muted")} role="status">
            {t("data.added.saved.loading")}
          </Text>
        ) : removal.isError ? (
          <Stack gap={8}>
            <ErrorNote error={removal.error} />
            <div>
              <ActionButton
                onClick={() => {
                  setAsking(false);
                }}
              >
                {t("data.added.saved.keep")}
              </ActionButton>
            </div>
          </Stack>
        ) : (
          <RemovalForm
            // What was shown stands for its token: a changed answer starts the choices again.
            key={removal.data.token}
            batch={batch}
            removal={removal.data}
            remove={remove}
            onDone={() => {
              setAsking(false);
              onRemoved();
            }}
            onCancel={() => {
              setAsking(false);
            }}
          />
        ))}
    </li>
  );
}

/** The saved batches of rows that assistants prepared; nothing while there are none. */
export function AddedBatchesSection() {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const { current } = usePortfolio();
  const batches = useSavedBatches();
  const [removed, setRemoved] = useState(false);
  const list = batches.data ?? [];
  if (list.length === 0 && !removed) return null;
  return (
    <Panel labelledBy="added-batches-title" fb="added-batches">
      <SectionTitle
        id="added-batches-title"
        title={t("data.added.saved.title")}
        note={t("data.added.saved.note")}
      />
      {removed && (
        <Note tone="gain" role="status">
          <span aria-hidden="true">✓ </span>
          {t("data.added.saved.removed")}
        </Note>
      )}
      <ul style={{ margin: 0, padding: 0, display: "flex", flexDirection: "column", gap: 10 }}>
        {list.map((b) => (
          <BatchItem
            key={b.id}
            batch={b}
            canRemove={canManage && current?.is_demo !== true}
            onRemoved={() => {
              setRemoved(true);
            }}
          />
        ))}
      </ul>
    </Panel>
  );
}

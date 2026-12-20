import { Box, Checkbox, Stack, Text } from "@mantine/core";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { useSecurityName } from "../../analytics/securityNames";
import { token } from "../../theme/theme";
import type { Import, Proposal } from "./dataApi";
import { SecurityLink } from "./Notice";
import {
  accountName,
  actionQuestionId,
  type Answer,
  Failed,
  isolate,
  type Lookups,
  type QuestionItem,
  questionItems,
  rawLabel,
} from "./Questions";
import { ActionButton, Note, Panel, SectionTitle } from "./ui";

// What members' assistants suggest (docs/plan/21-connector-for-ai-assistants.md, "Proposed
// answers"): on the question's own card, and all together with a checkbox each. The reason and
// the source are the assistant's words: shown as plain text, never as a link.

interface Waiting {
  proposal: Proposal;
  /** Its question as a card's; null for tags, and for a file that isn't listed yet. */
  item: QuestionItem | null;
}

/** One that couldn't be approved, as it was shown, and why. */
export type Refused = Waiting & { code: string };

export interface Decide {
  approve: (chosen: Proposal[]) => void;
  decline: (proposal: Proposal) => void;
  approving: number[];
  declining: number | null;
}

/** The question a suggestion answers, with the id of its card. */
export function itemOf(p: Proposal, staged: Import[]): QuestionItem | null {
  if (p.actions) {
    const asked = p.actions;
    const imp = staged.find((i) => i.id === asked.import_id);
    if (!imp) return null;
    return { id: actionQuestionId(imp.id), kind: "action", imp, actions: asked.actions };
  }
  const one = <T,>(found: T | null | undefined): T[] => (found ? [found] : []);
  const items = questionItems(
    one(p.quiet),
    one(p.pair),
    p.arrivals,
    one(p.unmatched),
    [],
    [],
    one(p.cash_pair),
    one(p.track),
    one(p.closed),
    [],
    one(p.split),
    one(p.same_fund),
    one(p.security_kind),
  );
  return items[0] ?? null;
}

/** What its card shows once it is approved, as after the person's own answer. */
export function toAnswer(p: Proposal): Answer | null {
  const { answer } = p.answer;
  if (p.tags) return null;
  if (p.split) return { type: "confirmed", split: answer === "split" };
  if (p.closed) return { type: "confirmed", closed: answer === "closed" };
  if (p.same_fund) return { type: "confirmed", sameFund: answer === "same" };
  if (p.track) return { type: "confirmed", trackId: p.answer.track_id ?? null };
  if (answer === "arrival" && typeof p.answer.account_id === "number")
    return { type: "confirmed", accountId: p.answer.account_id };
  switch (answer) {
    case "sold":
    case "given":
    case "elsewhere":
    case "not_a_transfer":
      return { type: "confirmed", outcome: answer };
    case "bond":
    case "mutual_fund":
    case "money_market":
    case "stock":
    case "etf":
      return { type: "confirmed", securityKind: answer };
    default:
      return { type: "confirmed" };
  }
}

/** The suggested answer, in the words of the card's own buttons. */
function useAnswerText(lookups: Lookups): (p: Proposal) => string {
  const { t, i18n } = useTranslation();
  return (p) => {
    const { answer, track_id, account_id, types, tags } = p.answer;
    if (p.tags) {
      const list = new Intl.ListFormat(i18n.language, { type: "conjunction" });
      return t("data.proposals.tags", { tags: list.format(tags.map(isolate)) });
    }
    if (p.actions)
      return types
        .map((a) => {
          const type = t(`data.types.${a.type}`);
          return types.length === 1
            ? type
            : t("data.proposals.typeOf", { action: isolate(rawLabel(a)), type });
        })
        .join(" · ");
    if (p.quiet) return t("data.quiet.none");
    if (p.split) {
      if (answer === "split") return t("data.splits.yes");
      const bought = Number(p.split.units_after) > Number(p.split.units_before);
      return t(bought ? "data.splits.bought" : "data.splits.sold");
    }
    if (p.pair) return t("data.pair.yes");
    if (p.cash_pair) return t(answer === "pair" ? "data.cash.yes" : "data.cash.no");
    if (answer === "arrival")
      return t("data.arrival.yes", { account: isolate(accountName(lookups, account_id ?? null)) });
    if (p.track) {
      const name = p.track.candidates.find((c) => c.track_id === track_id)?.name;
      return track_id === null || track_id === undefined
        ? t("data.track.none")
        : t("data.track.yes", { track: isolate(name ?? String(track_id)) });
    }
    if (p.closed) return t(answer === "closed" ? "data.closed.yes" : "data.closed.no");
    if (p.same_fund) return t(answer === "same" ? "data.sameFund.yes" : "data.sameFund.no");
    if (p.security_kind) return t(`security.kinds.${answer}`);
    return t(`data.outcome.${answer}`);
  };
}

function Line({ label, children }: { label: string; children: ReactNode }) {
  return (
    <Text fz={14} lh={1.5} style={{ overflowWrap: "anywhere" }}>
      <span style={{ color: token("muted") }}>{label}</span> {children}
    </Text>
  );
}

/** Who suggests what, why, where it was found, and what approving it does. */
function What({
  proposal: p,
  lookups,
  answerId,
}: {
  proposal: Proposal;
  lookups: Lookups;
  answerId?: string;
}) {
  const { t } = useTranslation();
  const answerText = useAnswerText(lookups);
  const who = p.mine
    ? t("data.proposals.mine")
    : p.sender === null
      ? t("data.proposals.anyone")
      : t("data.proposals.theirs", { name: isolate(p.sender) });
  return (
    <Stack gap={2}>
      <Text id={answerId} fz={15} fw={600} lh={1.5} style={{ overflowWrap: "anywhere" }}>
        {who} {answerText(p)}
      </Text>
      <Line label={t("data.proposals.reason")}>
        <bdi>{p.reason}</bdi>
      </Line>
      <Line label={t("data.proposals.source")}>
        <bdi>{p.source}</bdi>
      </Line>
      <Line label={t("data.proposals.effect")}>
        {t(`data.proposals.effects.${p.security_kind ? "kind" : p.answer.answer}`)}
      </Line>
    </Stack>
  );
}

function DeclineButton({
  proposal,
  lookups,
  decide,
}: {
  proposal: Proposal;
  lookups: Lookups;
  decide: Decide;
}) {
  const { t } = useTranslation();
  const answerText = useAnswerText(lookups);
  return (
    <ActionButton
      aria-label={t("data.proposals.declineLabel", { answer: answerText(proposal) })}
      loading={decide.declining === proposal.id}
      disabled={decide.declining !== null || decide.approving.length > 0}
      onClick={() => {
        decide.decline(proposal);
      }}
    >
      {t("data.proposals.decline")}
    </ActionButton>
  );
}

/** On the question's own card. `decide`: null for someone who only views the portfolio. */
export function Suggestion({
  proposal,
  lookups,
  decide,
}: {
  proposal: Proposal;
  lookups: Lookups;
  decide: Decide | null;
}) {
  const { t } = useTranslation();
  return (
    <Box
      data-fb="suggested-answer"
      style={{ background: token("accent-soft"), borderRadius: 12, padding: "12px 14px" }}
    >
      <Stack gap={10}>
        <What proposal={proposal} lookups={lookups} />
        {decide && (
          <Box style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>
            <ActionButton
              primary
              loading={decide.approving.includes(proposal.id)}
              disabled={decide.declining !== null || decide.approving.length > 0}
              onClick={() => {
                decide.approve([proposal]);
              }}
            >
              {t("data.proposals.approve")}
            </ActionButton>
            <DeclineButton proposal={proposal} lookups={lookups} decide={decide} />
          </Box>
        )}
      </Stack>
    </Box>
  );
}

/** All that wait, to approve several at once: none is ticked beforehand. One alone that its own
 * card shows isn't repeated here. */
export function SuggestedAnswers({
  waiting,
  refused,
  questionOf,
  onCard,
  lookups,
  decide,
  error,
}: {
  waiting: Waiting[];
  refused: Refused[];
  questionOf: (item: QuestionItem) => ReactNode;
  /** Whether a question's card shows it. */
  onCard: (proposal: Proposal) => boolean;
  lookups: Lookups;
  decide: Decide;
  error: unknown;
}) {
  const { t } = useTranslation();
  const nameOf = useSecurityName();
  // By what was shown, so one that changed since it was ticked isn't ticked any more.
  const [ticked, setTicked] = useState<ReadonlySet<string>>(new Set());
  const listed = waiting.filter(({ proposal, item }) => item !== null || proposal.tags);
  const chosen = listed.map((w) => w.proposal).filter((p) => ticked.has(p.seen));
  const asks = ({ proposal: { tags }, item }: Waiting): ReactNode =>
    item
      ? questionOf(item)
      : tags && (
          <SecurityLink id={tags.security_id}>
            {t("data.proposals.tagsQuestion", {
              security: isolate(nameOf(tags.security_id, tags.security_name)),
            })}
          </SecurityLink>
        );
  return (
    <>
      {refused.length > 0 && (
        <Note tone="warn" role="alert">
          {t("data.proposals.refused")}
          <ul style={{ margin: 0, paddingInlineStart: 20 }}>
            {refused.map((r) => (
              <li key={r.proposal.id}>
                {asks(r)}{" "}
                {t(`data.errors.${r.code}`, { defaultValue: t("data.errors.question_closed") })}
              </li>
            ))}
          </ul>
        </Note>
      )}
      <Failed error={error} />
      {(listed.length > 1 || listed.some((w) => !onCard(w.proposal))) && (
        <Panel labelledBy="suggested-title" fb="suggested-answers">
          <SectionTitle
            id="suggested-title"
            order={3}
            title={t("data.proposals.title")}
            note={`${t("data.proposals.note")} ${t("data.proposals.pick")}`}
          />
          <ul style={{ listStyle: "none", margin: 0, padding: 0 }}>
            {listed.map((w) => {
              const { proposal } = w;
              const labelId = `suggested-${String(proposal.id)}`;
              return (
                <li
                  key={proposal.id}
                  style={{
                    display: "flex",
                    flexWrap: "wrap",
                    gap: 12,
                    padding: "14px 0",
                    borderTop: `1px solid ${token("line")}`,
                  }}
                >
                  <Checkbox
                    size="md"
                    aria-labelledby={`${labelId} ${labelId}-answer`}
                    checked={ticked.has(proposal.seen)}
                    disabled={decide.approving.length > 0}
                    onChange={(e) => {
                      const on = e.currentTarget.checked;
                      setTicked((prev) => {
                        const next = new Set(prev);
                        if (on) next.add(proposal.seen);
                        else next.delete(proposal.seen);
                        return next;
                      });
                    }}
                  />
                  <Stack gap={6} style={{ flex: "1 1 240px", minWidth: 0 }}>
                    <Box id={labelId}>
                      <Text component="div" fz={15} lh={1.45}>
                        {asks(w)}
                      </Text>
                    </Box>
                    <What proposal={proposal} lookups={lookups} answerId={`${labelId}-answer`} />
                  </Stack>
                  <DeclineButton proposal={proposal} lookups={lookups} decide={decide} />
                </li>
              );
            })}
          </ul>
          <Box>
            <ActionButton
              primary
              disabled={chosen.length === 0 || decide.declining !== null}
              loading={decide.approving.length > 0}
              onClick={() => {
                decide.approve(chosen);
              }}
            >
              {t("data.proposals.approveChosen")}
            </ActionButton>
          </Box>
        </Panel>
      )}
    </>
  );
}

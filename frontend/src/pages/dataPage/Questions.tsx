import {
  Box,
  NativeSelect,
  SimpleGrid,
  Skeleton,
  Stack,
  Text,
  Title,
  UnstyledButton,
} from "@mantine/core";
import { useMediaQuery } from "@mantine/hooks";
import { createContext, type ReactNode, useContext, useState } from "react";
import { Trans, useTranslation } from "react-i18next";

import { useSecurityName, useShownName } from "../../analytics/securityNames";
import { useMe, useNotAdmin } from "../../auth/useMe";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatMonth, formatNumber, formatUnits } from "../../lib/format";
import { usePortfolio } from "../../portfolio/PortfolioProvider";
import { type CurrencyQuestion, useCurrencyQuestions } from "../../portfolio/useCurrencyQuestions";
import { type KindQuestion, useKindQuestions } from "../../portfolio/useKindQuestions";
import { useOpenQuestions } from "../../portfolio/useOpenQuestions";
import { type SameFundQuestion, useSameFundQuestions } from "../../portfolio/useSameFundQuestions";
import {
  type SecurityQuestion,
  useFactValue,
  useSecurityQuestions,
} from "../../portfolio/useSecurityQuestions";
import {
  type SuggestionQuestion,
  useSuggestionQuestions,
} from "../../portfolio/useSuggestionQuestions";
import { PHONE_QUERY } from "../../shell/nav";
import { token } from "../../theme/theme";
import { useFactText } from "../returns/factText";
import { usePercent } from "../returns/FundDetails";
import { SourceLinks } from "../SourceLinks";
import { CurrencyForm } from "./CurrencyForm";
import {
  type Account,
  type AccountHealth,
  type Answered,
  type Arrival,
  type CashPair,
  type Chosen,
  type ClosedQuestion,
  type Import,
  type Pair,
  type Proposal,
  type Quiet,
  type QuietPeriod,
  type Security,
  type SplitAnswer,
  type SplitQuestion,
  type TrackLink,
  type TransactionType,
  type TransferOutcome,
  type Unmatched,
  useAccounts,
  useAccountsHealth,
  useAnswerClosed,
  useAnswerKind,
  useAnswerSameFund,
  useAnswerSecurity,
  useAnswerSplit,
  useAnswerSuggestion,
  useAnswerTrackLink,
  useApproveProposals,
  useClosedQuestions,
  useConfirmArrival,
  useConfirmedQuiet,
  useConfirmPair,
  useConfirmQuiet,
  useDeclineProposal,
  usePortfolioScope,
  useProposals,
  useQuietSuggestions,
  useRecordOutcome,
  useSecurities,
  useSplitQuestions,
  useStagedPreviews,
  useTrackLinks,
  useTransferSuggestions,
  useUndoClosed,
  useUndoQuiet,
  useUndoSecurityAnswer,
  useUndoSplit,
  useUndoSuggestionAnswer,
  useUndoTrackLink,
  useUndoTransfer,
  useUpdateImport,
} from "./dataApi";
import { OPEN_CARDS } from "./importFlow";
import { NoteText, SecurityLink } from "./Notice";
import { itemOf, type Refused, SuggestedAnswers, Suggestion, toAnswer } from "./Proposals";
import { ActionButton, errorCode, Note } from "./ui";

// Questions for you: what only the user can answer, as cards with a suggested answer,
// "not now", the result once answered and "change answer" (undoing returns the question).

export const TRANSACTION_TYPES: readonly Exclude<TransactionType, "UNKNOWN">[] = [
  "BUY",
  "SELL",
  "CASH_DEPOSIT",
  "CASH_WITHDRAWAL",
  "SECURITY_TRANSFER_IN",
  "SECURITY_TRANSFER_OUT",
  "DIVIDEND",
  "INTEREST",
  "STAKING_REWARD",
  "FEE_MGMT",
  "FEE_ACCOUNT",
  "FEE_CUSTODY",
  "FEE_OTHER",
  "TAX",
  "TAX_REFUND",
  "CRYPTO_BUY",
  "INTERNAL_TRANSFER",
  "FX_CONVERSION",
  "FUND_RETURN",
  "INSURANCE",
];

export type QuestionItem =
  | { id: string; kind: "quiet"; quiet: Quiet }
  | { id: string; kind: "split"; split: SplitQuestion }
  | { id: string; kind: "pair"; pair: Pair }
  | { id: string; kind: "cashPair"; pair: CashPair }
  | { id: string; kind: "arrival"; arrivals: Arrival[] }
  | { id: string; kind: "unmatched"; unmatched: Unmatched }
  | { id: string; kind: "action"; imp: Import; actions: UnknownAction[] }
  | { id: string; kind: "currency"; security: CurrencyQuestion }
  | { id: string; kind: "security"; question: SecurityQuestion }
  | { id: string; kind: "suggestion"; question: SuggestionQuestion }
  | { id: string; kind: "track"; link: TrackLink }
  | { id: string; kind: "closed"; closed: ClosedQuestion }
  | { id: string; kind: "sameFund"; question: SameFundQuestion }
  | { id: string; kind: "whatKind"; question: KindQuestion };

/** What the question "what is it?" may be answered with, the likeliest first. */
const SECURITY_KINDS = ["bond", "mutual_fund", "money_market", "stock", "etf"] as const;
type SecurityKindAnswer = (typeof SECURITY_KINDS)[number];

export type UnknownAction = NonNullable<Import["preview"]>["unknown_actions"][number];

/** What the user said: confirmed through the API, or kept in this page only. */
export type Answer =
  | {
      type: "confirmed";
      accountId?: number;
      outcome?: TransferOutcome;
      currency?: string;
      /** A track answer: the track chosen, or null for "none of these". */
      trackId?: number | null;
      /** A closed-account answer: yes (closed) or no (keeps expecting reports). */
      closed?: boolean;
      /** A split question's answer: a split or bonus (true), or a trade (false). */
      split?: boolean;
      /** A shared security's answer: what the report says, or what tik has. */
      accepted?: boolean;
      /** A same-fund answer: yes (one fund, joined) or no (different funds). */
      sameFund?: boolean;
      /** What the user said a security is. */
      securityKind?: SecurityKindAnswer;
    }
  | { type: "upload" }
  | { type: "later" };

/** A held file's question card: one per file, asking about each of its unknown actions. */
export function actionQuestionId(importId: number): string {
  return `q-action-${String(importId)}`;
}

/** A security's currency card: one per security whose currency is unknown. */
export function currencyQuestionId(securityId: number): string {
  return `q-currency-${String(securityId)}`;
}

/** A shared security's card: one per thing a report says about it. */
export function securityQuestionId(claimId: number): string {
  return `q-security-${String(claimId)}`;
}

/** An account's track card: one per pension account whose track is asked about. */
export function trackQuestionId(accountId: number): string {
  return `q-track-${String(accountId)}`;
}

/** An account's "is it closed" card: one per account and data date, so a newer file's question
 * is a new card, not the answered one. */
export function closedQuestionId(accountId: number, dataAsOf: string): string {
  return `q-closed-${String(accountId)}-${dataAsOf}`;
}

/** A "same fund?" card: one per pair of entries. */
export function sameFundQuestionId(survivorId: number, duplicateId: number): string {
  return `q-samefund-${String(survivorId)}-${String(duplicateId)}`;
}

/** The card of a value that someone suggests for a shared security. */
export function suggestionQuestionId(suggestionId: number): string {
  return `q-suggestion-${String(suggestionId)}`;
}

/** A "what is it?" card: one per security that no list has. */
export function kindQuestionId(securityId: number): string {
  return `q-kind-${String(securityId)}`;
}

/** Every open question, in a stable order: quiet periods, transfers, held files, currencies. */
export function questionItems(
  quiet: Quiet[],
  pairs: Pair[],
  arrivals: Arrival[],
  unmatched: Unmatched[],
  staged: Import[],
  currencies: CurrencyQuestion[] = [],
  cashPairs: CashPair[] = [],
  tracks: TrackLink[] = [],
  closed: ClosedQuestion[] = [],
  facts: SecurityQuestion[] = [],
  splits: SplitQuestion[] = [],
  sameFunds: SameFundQuestion[] = [],
  kinds: KindQuestion[] = [],
  suggested: SuggestionQuestion[] = [],
): QuestionItem[] {
  const byOut = new Map<number, Arrival[]>();
  for (const a of arrivals) byOut.set(a.out_id, [...(byOut.get(a.out_id) ?? []), a]);
  // A transfer out with a pair to link isn't also asked about as a lone arrival.
  const paired = new Set(pairs.map((p) => p.out_id));
  return [
    ...quiet.map((q): QuestionItem => ({
      id: `q-quiet-${String(q.account_id)}-${q.start}-${q.end}`,
      kind: "quiet",
      quiet: q,
    })),
    ...splits.map((s): QuestionItem => ({
      id: splitKey(s),
      kind: "split",
      split: s,
    })),
    ...pairs.map((p): QuestionItem => ({
      id: `q-pair-${String(p.out_id)}-${String(p.in_id)}`,
      kind: "pair",
      pair: p,
    })),
    ...cashPairs.map((p): QuestionItem => ({
      id: `q-cash-${String(p.out_id)}-${String(p.in_id)}`,
      kind: "cashPair",
      pair: p,
    })),
    ...[...byOut.entries()]
      .filter(([out]) => !paired.has(out))
      .map(([out, list]): QuestionItem => ({
        id: `q-arrival-${String(out)}`,
        kind: "arrival",
        arrivals: list,
      })),
    ...unmatched.map((u): QuestionItem => ({
      id: `q-unmatched-${String(u.out_id)}`,
      kind: "unmatched",
      unmatched: u,
    })),
    ...staged.flatMap((imp): QuestionItem[] => {
      const actions = imp.preview?.unknown_actions ?? [];
      return actions.length ? [{ id: actionQuestionId(imp.id), kind: "action", imp, actions }] : [];
    }),
    ...currencies.map((security): QuestionItem => ({
      id: currencyQuestionId(security.security_id),
      kind: "currency",
      security,
    })),
    ...facts.map((question): QuestionItem => ({
      id: securityQuestionId(question.id),
      kind: "security",
      question,
    })),
    ...suggested.map((question): QuestionItem => ({
      id: suggestionQuestionId(question.id),
      kind: "suggestion",
      question,
    })),
    ...sameFunds.map((question): QuestionItem => ({
      id: sameFundQuestionId(question.survivor_id, question.duplicate_id),
      kind: "sameFund",
      question,
    })),
    ...kinds.map((question): QuestionItem => ({
      id: kindQuestionId(question.security_id),
      kind: "whatKind",
      question,
    })),
    ...tracks
      .filter((link) => link.open)
      .map((link): QuestionItem => ({
        id: trackQuestionId(link.account_id),
        kind: "track",
        link,
      })),
    ...closed
      .filter((c) => c.open)
      .map((c): QuestionItem => ({
        id: closedQuestionId(c.account_id, c.data_as_of),
        kind: "closed",
        closed: c,
      })),
  ];
}

export function isOpen(answer: Answer | undefined): boolean {
  return answer === undefined || answer.type === "later";
}

export interface Lookups {
  accounts: Map<number, Account>;
  securities: Map<number, Security>;
  health: Map<number, AccountHealth>;
  tracks: Map<number, TrackLink>;
}

export function accountName(lookups: Lookups, id: number | null): string {
  const account = id === null ? undefined : lookups.accounts.get(id);
  return account?.display_name ?? "";
}

function securityName(lookups: Lookups, id: number): string {
  const s = lookups.securities.get(id);
  return s ? s.name : "";
}

/** What an assistant suggests for the question of the card inside. */
const Suggested = createContext<ReactNode>(null);

/** What the report itself says of it, shown as it is there. */
function rawOf(item: QuestionItem): string | undefined {
  if (item.kind === "track") return item.link.report_name ?? undefined;
  const only = item.kind === "action" && item.actions.length === 1 ? item.actions[0] : undefined;
  return only && rawLabel(only);
}

/** What a card asks, also where an assistant's answer to it is listed (`Proposals`). */
function QuestionText({ item, lookups }: { item: QuestionItem; lookups: Lookups }): ReactNode {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const nameOf = useSecurityName();
  const units = (value: string) => formatNumber(value, language, decimalsOf(value));
  switch (item.kind) {
    case "quiet":
      return t("data.quiet.question", {
        account: accountName(lookups, item.quiet.account_id),
        start: formatDate(item.quiet.start),
        end: formatDate(item.quiet.end),
      });
    case "split": {
      const s = item.split;
      return (
        <Trans
          t={t}
          i18nKey="data.splits.question"
          values={{
            security_name: nameOf(s.security_id, s.security_name),
            account: accountName(lookups, s.account_id),
            start: formatDate(s.start),
            end: formatDate(s.end),
            before: formatUnits(s.units_before, language),
            after: formatUnits(s.units_after, language),
          }}
          components={{ security: <SecurityLink id={s.security_id} /> }}
        />
      );
    }
    case "pair":
      return t("data.pair.question", {
        quantity: units(item.pair.quantity),
        security: securityName(lookups, item.pair.security_id),
        count: item.pair.business_days,
      });
    case "cashPair": {
      const p = item.pair;
      const money = (value: string) =>
        formatMoney(value, p.currency, language, { amount: "single" });
      return t(p.out_amount === p.in_amount ? "data.cash.question" : "data.cash.questionDiffers", {
        amount: money(p.out_amount),
        arrived: money(p.in_amount),
        sender: accountName(lookups, p.sender_id),
        account: accountName(lookups, p.account_id),
        outDate: formatDate(p.out_date),
        inDate: formatDate(p.in_date),
      });
    }
    case "arrival": {
      const first = item.arrivals[0];
      if (!first) return null;
      const accounts = receivers(item.arrivals);
      return t(accounts.length === 1 ? "data.arrival.question" : "data.arrival.questionMany", {
        quantity: units(first.quantity),
        security: securityName(lookups, first.security_id),
        sender: accountName(lookups, first.sender_id),
        date: formatDate(first.value_date),
        account: accountName(lookups, accounts[0] ?? null),
      });
    }
    case "unmatched": {
      const u = item.unmatched;
      return t("data.unmatched.question", {
        quantity: units(u.quantity),
        security: securityName(lookups, u.security_id),
        sender: accountName(lookups, u.sender_id),
        date: formatDate(u.value_date),
      });
    }
    case "action": {
      const account = accountName(lookups, item.imp.account_id) || item.imp.file_name;
      return item.actions.length === 1
        ? t("data.action.question", { account })
        : t("data.action.questionMany", { account, count: item.actions.length });
    }
    case "track":
      return t("data.track.question", { account: accountName(lookups, item.link.account_id) });
    case "closed":
      return t("data.closed.question", {
        account: isolate(accountName(lookups, item.closed.account_id)),
        date: formatDate(item.closed.data_as_of),
      });
    case "sameFund":
    case "whatKind":
      return <NoteText note={item.question.note} />;
    case "currency":
    case "security":
      return null; // an administrator's, which no assistant answers
  }
}

/** Every account that could have received the units (the same list on each row of one transfer). */
function receivers(arrivals: Arrival[]): number[] {
  const first = arrivals[0];
  return first?.accounts.length ? first.accounts : arrivals.map((a) => a.account_id);
}

function QuestionCard({
  id,
  kind,
  question,
  raw,
  why,
  open,
  children,
}: {
  id: string;
  kind: string;
  question: ReactNode;
  raw?: string | undefined;
  why: ReactNode;
  open: boolean;
  children: ReactNode;
}) {
  const { t } = useTranslation();
  const suggestion = useContext(Suggested);
  return (
    <Box
      id={id}
      tabIndex={-1}
      component="article"
      data-fb="question-card"
      aria-label={kind}
      style={{
        minWidth: 0,
        background: token("card"),
        borderRadius: 20,
        padding: "20px 22px",
        border: `1px solid ${open ? token("line") : "transparent"}`,
      }}
    >
      <Stack gap={10}>
        <Text
          component="span"
          fz={13}
          fw={600}
          style={{
            alignSelf: "flex-start",
            color: token("accent-text"),
            background: token("accent-soft"),
            padding: "3px 10px",
            borderRadius: 999,
          }}
        >
          {kind}
        </Text>
        <Title order={3} fz={16} fw={600} lh={1.45}>
          {question}
        </Title>
        {raw !== undefined && (
          <Text fz={14} c={token("muted")}>
            {t("data.questions.inReport")}{" "}
            <bdi
              style={{
                fontWeight: 600,
                color: token("text"),
                background: token("soft"),
                padding: "3px 10px",
                borderRadius: 8,
              }}
            >
              {raw}
            </bdi>
          </Text>
        )}
        <Text fz={14} c={token("muted")} lh={1.5}>
          {why}
        </Text>
        {open && suggestion}
        {children}
      </Stack>
    </Box>
  );
}

/** The result after an answer, with "change answer" where the answer can be taken back. */
function Done({
  good,
  children,
  onChange,
  changeLabel,
  pending = false,
}: {
  good: boolean;
  children: ReactNode;
  onChange?: (() => void) | undefined;
  changeLabel?: string;
  /** The change is on its way: the button waits. */
  pending?: boolean;
}) {
  const { t } = useTranslation();
  return (
    <Box
      role="status"
      style={{
        display: "flex",
        flexWrap: "wrap",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 8,
        background: token(good ? "gain-soft" : "soft"),
        color: token(good ? "gain" : "text"),
        borderRadius: 12,
        padding: "10px 12px",
        fontSize: 14,
        lineHeight: 1.5,
      }}
    >
      <span style={{ flex: "1 1 200px" }}>{children}</span>
      {onChange && (
        <ActionButton
          variant="subtle"
          onClick={onChange}
          loading={pending}
          c={token("link")}
          td="underline"
        >
          {changeLabel ?? t("data.questions.changeAnswer")}
        </ActionButton>
      )}
    </Box>
  );
}

function ReadOnly() {
  const { t } = useTranslation();
  const { current } = usePortfolio();
  return (
    <Text fz={13} c={token("muted")}>
      {t(current?.is_demo ? "demo.noAnswers" : "data.questions.managerCanAnswer")}
    </Text>
  );
}

export function Failed({ error }: { error: unknown }) {
  const { t } = useTranslation();
  if (!error) return null;
  return (
    <Note tone="loss" role="alert">
      {t(`data.errors.${errorCode(error)}`, { defaultValue: t("data.errors.unknown") })}
    </Note>
  );
}

interface CardProps<K extends QuestionItem["kind"]> {
  item: Extract<QuestionItem, { kind: K }>;
  answer: Answer | undefined;
  onAnswer: (answer: Answer | undefined) => void;
  lookups: Lookups;
  canManage: boolean;
}

function Buttons({ children }: { children: ReactNode }) {
  return <Box style={{ display: "flex", flexWrap: "wrap", gap: 10 }}>{children}</Box>;
}

/** "Change answer" for a transfer: undoing returns the question. */
function useChangeTransfer(outId: number, onAnswer: (answer: Answer | undefined) => void) {
  const undo = useUndoTransfer();
  return {
    undo,
    change: () => {
      undo.mutate(outId, {
        onSuccess: () => {
          onAnswer(undefined);
        },
      });
    },
  };
}

function QuietCard({ item, answer, onAnswer, lookups, canManage }: CardProps<"quiet">) {
  const { t } = useTranslation();
  const confirm = useConfirmQuiet();
  const confirmed = useConfirmedQuiet();
  const undo = useUndoQuiet();
  const q = item.quiet;
  const account = accountName(lookups, q.account_id);
  const dates = { start: formatDate(q.start), end: formatDate(q.end) };
  const why = q.last_trade
    ? t("data.quiet.whyLastTrade", { lastTrade: formatDate(q.last_trade) })
    : t("data.quiet.why");
  let body: ReactNode;
  if (answer?.type === "confirmed") {
    const recorded = confirmed.data?.find(
      (c) => c.account_id === q.account_id && c.start === q.start && c.end === q.end,
    );
    body = (
      <>
        <Done
          good
          pending={undo.isPending}
          onChange={
            canManage && recorded
              ? () => {
                  undo.mutate(recorded.id, {
                    onSuccess: () => {
                      onAnswer(undefined);
                    },
                  });
                }
              : undefined
          }
        >
          {t("data.quiet.doneNone", { account, ...dates })}
        </Done>
        <Failed error={undo.error} />
      </>
    );
  } else if (answer?.type === "upload") {
    body = (
      <Done
        good={false}
        onChange={() => {
          onAnswer(undefined);
        }}
      >
        {t("data.quiet.doneUpload", { account, ...dates })}
      </Done>
    );
  } else if (!canManage) {
    body = <ReadOnly />;
  } else {
    body = (
      <>
        <Buttons>
          <ActionButton
            primary
            loading={confirm.isPending}
            onClick={() => {
              confirm.mutate(
                { account_id: q.account_id, start: q.start, end: q.end },
                {
                  onSuccess: () => {
                    onAnswer({ type: "confirmed" });
                  },
                },
              );
            }}
          >
            {t("data.quiet.none")}
          </ActionButton>
          <ActionButton
            onClick={() => {
              onAnswer({ type: "upload" });
            }}
          >
            {t("data.quiet.some")}
          </ActionButton>
        </Buttons>
        <Failed error={confirm.error} />
      </>
    );
  }
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.quiet.kind")}
      question={<QuestionText item={item} lookups={lookups} />}
      why={why}
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

function SplitCard({ item, answer, onAnswer, lookups, canManage }: CardProps<"split">) {
  const { t } = useTranslation();
  const send = useAnswerSplit();
  const answers = useSplitQuestions();
  const undo = useUndoSplit();
  const s = item.split;
  const account = accountName(lookups, s.account_id);
  // More units after: bought; fewer: sold (quantities, compared as numbers).
  const bought = Number(s.units_after) > Number(s.units_before);
  const name = useSecurityName()(s.security_id, s.security_name);
  const dates = { start: formatDate(s.start), end: formatDate(s.end) };
  const answerWith = (split: boolean) => {
    send.mutate(
      {
        account_id: s.account_id,
        security_id: s.security_id,
        start: s.start,
        end: s.end,
        split,
      },
      {
        onSuccess: () => {
          onAnswer({ type: "confirmed", split });
        },
      },
    );
  };
  let body: ReactNode;
  if (answer?.type === "confirmed") {
    const recorded = answers.data?.answered.find((a) => sameSplit(a, s));
    const key = answer.split ? "doneSplit" : bought ? "doneBought" : "doneSold";
    body = (
      <>
        <Done
          good
          pending={undo.isPending}
          onChange={
            canManage && recorded
              ? () => {
                  undo.mutate(recorded.id, {
                    onSuccess: () => {
                      onAnswer(undefined);
                    },
                  });
                }
              : undefined
          }
        >
          {t(`data.splits.${key}`, { security: name, account, ...dates })}
        </Done>
        <Failed error={undo.error} />
      </>
    );
  } else if (!canManage) {
    body = <ReadOnly />;
  } else {
    body = (
      <>
        <Buttons>
          <ActionButton
            primary
            loading={send.isPending}
            onClick={() => {
              answerWith(true);
            }}
          >
            {t("data.splits.yes")}
          </ActionButton>
          <ActionButton
            loading={send.isPending}
            onClick={() => {
              answerWith(false);
            }}
          >
            {bought ? t("data.splits.bought") : t("data.splits.sold")}
          </ActionButton>
        </Buttons>
        <Failed error={send.error} />
      </>
    );
  }
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.splits.kind")}
      question={<QuestionText item={item} lookups={lookups} />}
      why={t("data.splits.why", { account, end: dates.end })}
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

function sameSplit(
  a: Pick<SplitAnswer, "account_id" | "security_id" | "start" | "end">,
  s: Pick<SplitQuestion, "account_id" | "security_id" | "start" | "end">,
): boolean {
  return (
    a.account_id === s.account_id &&
    a.security_id === s.security_id &&
    a.start === s.start &&
    a.end === s.end
  );
}

function PairCard({ item, answer, onAnswer, lookups, canManage }: CardProps<"pair">) {
  const { t } = useTranslation();
  const confirm = useConfirmPair();
  const p = item.pair;
  const { undo, change } = useChangeTransfer(p.out_id, onAnswer);
  let body: ReactNode;
  if (answer?.type === "confirmed") {
    body = (
      <>
        <Done good pending={undo.isPending} onChange={canManage ? change : undefined}>
          {t("data.pair.done")}
        </Done>
        <Failed error={undo.error} />
      </>
    );
  } else if (!canManage) {
    body = <ReadOnly />;
  } else {
    body = (
      <>
        <Buttons>
          <ActionButton
            primary
            loading={confirm.isPending}
            onClick={() => {
              confirm.mutate(
                { out_id: p.out_id, in_id: p.in_id },
                {
                  onSuccess: () => {
                    onAnswer({ type: "confirmed" });
                  },
                },
              );
            }}
          >
            {t("data.pair.yes")}
          </ActionButton>
          <ActionButton
            onClick={() => {
              onAnswer({ type: "later" });
            }}
          >
            {t("data.questions.later")}
          </ActionButton>
        </Buttons>
        {answer?.type === "later" && (
          <Text fz={13} c={token("muted")}>
            {t("data.pair.laterNote")}
          </Text>
        )}
        <Failed error={confirm.error} />
      </>
    );
  }
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.transfer.kind")}
      question={<QuestionText item={item} lookups={lookups} />}
      why={t("data.pair.why")}
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

function CashPairCard({ item, answer, onAnswer, lookups, canManage }: CardProps<"cashPair">) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const confirm = useConfirmPair();
  const reject = useRecordOutcome();
  const p = item.pair;
  const { undo, change } = useChangeTransfer(p.out_id, onAnswer);
  const money = (value: string) => formatMoney(value, p.currency, language, { amount: "single" });
  const values = {
    amount: money(p.out_amount),
    arrived: money(p.in_amount),
    sender: accountName(lookups, p.sender_id),
    account: accountName(lookups, p.account_id),
    outDate: formatDate(p.out_date),
    inDate: formatDate(p.in_date),
  };
  let body: ReactNode;
  if (answer?.type === "confirmed") {
    body = (
      <>
        <Done
          good={answer.outcome === undefined}
          pending={undo.isPending}
          onChange={canManage ? change : undefined}
        >
          {answer.outcome === undefined ? t("data.cash.done", values) : t("data.cash.doneNo")}
        </Done>
        <Failed error={undo.error} />
      </>
    );
  } else if (!canManage) {
    body = <ReadOnly />;
  } else {
    body = (
      <>
        <Buttons>
          <ActionButton
            primary
            loading={confirm.isPending}
            disabled={reject.isPending}
            onClick={() => {
              confirm.mutate(
                { out_id: p.out_id, in_id: p.in_id },
                {
                  onSuccess: () => {
                    onAnswer({ type: "confirmed" });
                  },
                },
              );
            }}
          >
            {t("data.cash.yes")}
          </ActionButton>
          <ActionButton
            loading={reject.isPending}
            disabled={confirm.isPending}
            onClick={() => {
              reject.mutate(
                { out_id: p.out_id, in_id: p.in_id, outcome: "not_a_transfer" },
                {
                  onSuccess: () => {
                    onAnswer({ type: "confirmed", outcome: "not_a_transfer" });
                  },
                },
              );
            }}
          >
            {t("data.cash.no")}
          </ActionButton>
          <ActionButton
            onClick={() => {
              onAnswer({ type: "later" });
            }}
          >
            {t("data.questions.later")}
          </ActionButton>
        </Buttons>
        {answer?.type === "later" && (
          <Text fz={13} c={token("muted")}>
            {t("data.pair.laterNote")}
          </Text>
        )}
        <Failed error={confirm.error ?? reject.error} />
      </>
    );
  }
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.transfer.kind")}
      question={<QuestionText item={item} lookups={lookups} />}
      why={t("data.cash.why")}
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

function decimalsOf(value: string): number {
  const dot = value.indexOf(".");
  return dot === -1 ? 0 : Math.min(value.length - dot - 1, 8);
}

export const OUTCOMES: readonly TransferOutcome[] = ["sold", "elsewhere", "given"];

/** "What happened to them?": sold, moved to an account not in tik yet, or given away. */
function OutcomeChoice({
  outId,
  onAnswer,
  onBack,
}: {
  outId: number;
  onAnswer: (answer: Answer | undefined) => void;
  onBack?: () => void;
}) {
  const { t } = useTranslation();
  const record = useRecordOutcome();
  return (
    <Stack gap={10}>
      <Buttons>
        {OUTCOMES.map((outcome) => (
          <ActionButton
            key={outcome}
            loading={record.isPending && record.variables.outcome === outcome}
            disabled={record.isPending}
            onClick={() => {
              record.mutate(
                { out_id: outId, outcome },
                {
                  onSuccess: () => {
                    onAnswer({ type: "confirmed", outcome });
                  },
                },
              );
            }}
          >
            {t(`data.outcome.${outcome}`)}
          </ActionButton>
        ))}
        {onBack ? (
          <ActionButton onClick={onBack}>{t("data.outcome.back")}</ActionButton>
        ) : (
          <ActionButton
            onClick={() => {
              onAnswer({ type: "later" });
            }}
          >
            {t("data.questions.later")}
          </ActionButton>
        )}
      </Buttons>
      <Failed error={record.error} />
    </Stack>
  );
}

function OutcomeDone({
  outcome,
  date,
  onChange,
  pending,
  error,
}: {
  outcome: TransferOutcome;
  date: string;
  onChange: (() => void) | undefined;
  pending: boolean;
  error: unknown;
}) {
  const { t } = useTranslation();
  return (
    <>
      <Done good={false} pending={pending} onChange={onChange}>
        {t(`data.outcome.done.${outcome}`, { date })}
      </Done>
      <Failed error={error} />
    </>
  );
}

function ArrivalCard({ item, answer, onAnswer, lookups, canManage }: CardProps<"arrival">) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const confirm = useConfirmArrival();
  const first = item.arrivals[0];
  const accounts = receivers(item.arrivals);
  const single = accounts.length === 1;
  const [chosen, setChosen] = useState<number | null>(single ? (accounts[0] ?? null) : null);
  const [stage, setStage] = useState<"ask" | "what">("ask");
  const { undo, change } = useChangeTransfer(first?.out_id ?? 0, (value) => {
    setStage("ask");
    onAnswer(value);
  });
  if (!first) return null;
  const values = {
    quantity: formatNumber(first.quantity, language, decimalsOf(first.quantity)),
    security: securityName(lookups, first.security_id),
    sender: accountName(lookups, first.sender_id),
    date: formatDate(first.value_date),
    account: accountName(lookups, accounts[0] ?? null),
  };
  let body: ReactNode;
  if (answer?.type === "confirmed" && answer.outcome) {
    body = (
      <OutcomeDone
        outcome={answer.outcome}
        date={values.date}
        onChange={canManage ? change : undefined}
        pending={undo.isPending}
        error={undo.error}
      />
    );
  } else if (answer?.type === "confirmed") {
    body = (
      <>
        <Done good pending={undo.isPending} onChange={canManage ? change : undefined}>
          {t("data.arrival.done", {
            ...values,
            account: accountName(lookups, answer.accountId ?? accounts[0] ?? null),
          })}
        </Done>
        <Failed error={undo.error} />
      </>
    );
  } else if (!canManage) {
    body = <ReadOnly />;
  } else if (stage === "what") {
    body = (
      <>
        <Text fz={15} fw={600}>
          {t("data.outcome.prompt")}
        </Text>
        <OutcomeChoice
          outId={first.out_id}
          onAnswer={onAnswer}
          onBack={() => {
            setStage("ask");
          }}
        />
      </>
    );
  } else {
    body = (
      <>
        {!single && (
          <NativeSelect
            label={t("data.arrival.which")}
            value={chosen === null ? "" : String(chosen)}
            onChange={(e) => {
              setChosen(e.currentTarget.value ? Number(e.currentTarget.value) : null);
            }}
            data={[
              { value: "", label: t("data.arrival.choose") },
              ...accounts.map((id) => ({ value: String(id), label: accountName(lookups, id) })),
            ]}
            size="md"
          />
        )}
        <Buttons>
          <ActionButton
            primary
            disabled={chosen === null}
            loading={confirm.isPending}
            onClick={() => {
              if (chosen === null) return;
              const accountId = chosen;
              confirm.mutate(
                { out_id: first.out_id, account_id: accountId },
                {
                  onSuccess: () => {
                    onAnswer({ type: "confirmed", accountId });
                  },
                },
              );
            }}
          >
            {single ? t("data.arrival.yes", values) : t("data.questions.save")}
          </ActionButton>
          <ActionButton
            onClick={() => {
              setStage("what");
            }}
          >
            {single ? t("data.arrival.no") : t("data.arrival.noneOfThese")}
          </ActionButton>
          <ActionButton
            onClick={() => {
              onAnswer({ type: "later" });
            }}
          >
            {t("data.questions.later")}
          </ActionButton>
        </Buttons>
        {answer?.type === "later" && (
          <Text fz={13} c={token("muted")}>
            {t("data.arrival.laterNote")}
          </Text>
        )}
        <Failed error={confirm.error} />
      </>
    );
  }
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.transfer.kind")}
      question={<QuestionText item={item} lookups={lookups} />}
      why={t("data.arrival.why")}
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

function UnmatchedCard({ item, answer, onAnswer, lookups, canManage }: CardProps<"unmatched">) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const u = item.unmatched;
  const { undo, change } = useChangeTransfer(u.out_id, onAnswer);
  const values = {
    quantity: formatNumber(u.quantity, language, decimalsOf(u.quantity)),
    security: securityName(lookups, u.security_id),
    sender: accountName(lookups, u.sender_id),
    date: formatDate(u.value_date),
  };
  let body: ReactNode;
  if (answer?.type === "confirmed" && answer.outcome) {
    body = (
      <OutcomeDone
        outcome={answer.outcome}
        date={values.date}
        onChange={canManage ? change : undefined}
        pending={undo.isPending}
        error={undo.error}
      />
    );
  } else if (!canManage) {
    body = <ReadOnly />;
  } else {
    body = (
      <>
        <OutcomeChoice outId={u.out_id} onAnswer={onAnswer} />
        {answer?.type === "later" && (
          <Text fz={13} c={token("muted")}>
            {t("data.arrival.laterNote")}
          </Text>
        )}
      </>
    );
  }
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.transfer.kind")}
      question={<QuestionText item={item} lookups={lookups} />}
      why={t("data.unmatched.why")}
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

export function rawLabel(action: UnknownAction): string {
  return action.description ? `${action.raw_action} · ${action.description}` : action.raw_action;
}

function ActionCard({ item, answer, onAnswer, lookups, canManage }: CardProps<"action">) {
  const { t } = useTranslation();
  const imp = item.imp;
  const update = useUpdateImport(imp.id);
  const [types, setTypes] = useState<Record<string, TransactionType>>({});
  const account = accountName(lookups, imp.account_id) || imp.file_name;
  const asOf =
    imp.account_id === null ? null : (lookups.health.get(imp.account_id)?.data_as_of ?? null);
  const why = asOf
    ? t("data.action.whyAsOf", { account, date: formatDate(asOf) })
    : t("data.action.why", { account });
  const single = item.actions.length === 1;
  const complete = item.actions.every((a) => types[rawLabel(a)]);
  let body: ReactNode;
  if (answer?.type === "confirmed") {
    body = (
      <Done good>
        {t("data.action.done")}{" "}
        <a href="#add-title" style={{ color: token("link") }}>
          {t("data.action.toFile")}
        </a>
      </Done>
    );
  } else if (!canManage) {
    body = <ReadOnly />;
  } else {
    body = (
      <>
        {item.actions.map((action) => {
          const key = rawLabel(action);
          return (
            <NativeSelect
              key={key}
              label={single ? t("data.action.typeLabel") : t("data.action.typeOf", { action: key })}
              value={types[key] ?? ""}
              onChange={(e) => {
                const value = e.currentTarget.value as TransactionType | "";
                setTypes((prev) =>
                  Object.fromEntries([
                    ...Object.entries(prev).filter(([k]) => k !== key),
                    ...(value ? [[key, value] as const] : []),
                  ]),
                );
              }}
              data={[
                { value: "", label: t("data.action.choose") },
                ...TRANSACTION_TYPES.map((v) => ({ value: v, label: t(`data.types.${v}`) })),
              ]}
              size="md"
            />
          );
        })}
        <Buttons>
          <ActionButton
            primary
            disabled={!complete}
            loading={update.isPending}
            onClick={() => {
              const mappings = item.actions.flatMap((a) => {
                const type = types[rawLabel(a)];
                return type ? [{ raw_action: a.raw_action, description: a.description, type }] : [];
              });
              update.mutate(
                { mappings },
                {
                  onSuccess: () => {
                    onAnswer({ type: "confirmed" });
                  },
                },
              );
            }}
          >
            {t("data.questions.save")}
          </ActionButton>
          <ActionButton
            onClick={() => {
              onAnswer({ type: "later" });
            }}
          >
            {t("data.questions.later")}
          </ActionButton>
        </Buttons>
        <Text fz={13} c={token("muted")} lh={1.5}>
          {answer?.type === "later" ? t("data.action.stillOpen") : t("data.action.laterNote")}
        </Text>
        <Failed error={update.error} />
      </>
    );
  }
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.action.kind")}
      question={<QuestionText item={item} lookups={lookups} />}
      raw={rawOf(item)}
      why={why}
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

/** Asked of an administrator only, about any portfolio's security: their role here is no matter. */
function CurrencyCard({ item, answer, onAnswer }: CardProps<"currency">) {
  const { t } = useTranslation();
  const hosted = useMe().data?.is_local === false;
  const [changing, setChanging] = useState(false);
  const name = useShownName()(item.security);
  let body: ReactNode;
  const picked = answer?.type === "confirmed" ? answer.currency : undefined;
  if (picked !== undefined && !changing) {
    body = (
      <Done
        good
        onChange={() => {
          setChanging(true);
        }}
      >
        {t("data.currency.done", { security: name, currency: picked })}
      </Done>
    );
  } else {
    body = (
      <CurrencyForm
        question
        securityId={item.security.security_id}
        initial={picked ?? ""}
        onSaved={(currency) => {
          setChanging(false);
          onAnswer({ type: "confirmed", currency });
        }}
      />
    );
  }
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.currency.kind")}
      question={
        <Trans
          t={t}
          i18nKey="data.currency.question"
          values={{ security: name }}
          components={{ name: <bdi /> }}
        />
      }
      why={
        hosted
          ? `${t("data.currency.why")} ${t("data.currency.anyPortfolio")}`
          : t("data.currency.why")
      }
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

/** What a report says about a security that others hold too: take it, or keep what tik has. */
function SecurityFactCard({ item, answer, onAnswer }: CardProps<"security">) {
  const { t } = useTranslation();
  const hosted = useMe().data?.is_local === false;
  const { question } = item;
  const save = useAnswerSecurity(question);
  const undo = useUndoSecurityAnswer();
  const { merge } = question;
  const field = t(`securityFields.${question.field}`);
  const shown = useShownName();
  const name = isolate(shown(question));
  const factValue = useFactValue();
  const decide = (choice: "accept" | "keep") => () => {
    save.mutate(choice, {
      onSuccess: () => {
        onAnswer({ type: "confirmed", accepted: choice === "accept" });
      },
    });
  };
  const said = answer?.type === "confirmed" ? answer.accepted : undefined;
  const values = {
    security: name,
    other: merge ? isolate(shown(merge)) : isolate(""),
    field,
    reported: isolate(factValue(question.field, question.reported)),
    stored: question.stored === null ? "" : isolate(factValue(question.field, question.stored)),
  };
  let body: ReactNode;
  if (said !== undefined) {
    body = (
      <>
        <Done
          good={said}
          // A merge can't be taken back.
          onChange={
            said && merge
              ? undefined
              : () => {
                  undo.mutate(question.id, {
                    onSuccess: () => {
                      onAnswer(undefined);
                    },
                  });
                }
          }
          pending={undo.isPending}
        >
          {t(
            merge
              ? said
                ? "data.sharedSecurity.merged"
                : "data.sharedSecurity.notMerged"
              : said
                ? "data.sharedSecurity.accepted"
                : question.stored === null
                  ? "data.sharedSecurity.refused"
                  : "data.sharedSecurity.kept",
            values,
          )}
        </Done>
        <Failed error={undo.error} />
      </>
    );
  } else {
    body = (
      <>
        {merge && (
          <Text fz={14} fw={600} c={token("warn")}>
            {t("data.sharedSecurity.moves", {
              transactions: merge.transactions,
              holdings: merge.holdings,
              prices: merge.prices,
            })}
          </Text>
        )}
        {merge && merge.merges_as !== null && (
          <Text fz={14} fw={600} c={token("warn")}>
            {t("data.sharedSecurity.mergesAs", {
              ...values,
              kind: isolate(factValue("kind", merge.merges_as)),
              otherKind: isolate(factValue("kind", merge.kind)),
            })}
          </Text>
        )}
        {question.settles_kind !== null && (
          <Text fz={14}>
            {t("data.sharedSecurity.alsoKind", {
              kind: isolate(factValue("kind", question.settles_kind)),
              reported: values.reported,
            })}
          </Text>
        )}
        {question.links.length > 0 && (
          <Stack gap={4}>
            <Text fz={14}>{t("data.sharedSecurity.alsoSuggested", values)}</Text>
            <SourceLinks links={question.links} />
          </Stack>
        )}
        <Buttons>
          <ActionButton
            primary
            onClick={decide("accept")}
            loading={save.isPending && save.variables === "accept"}
            disabled={save.isPending}
          >
            {t(merge ? "data.sharedSecurity.merge" : "data.sharedSecurity.accept", values)}
          </ActionButton>
          <ActionButton
            onClick={decide("keep")}
            loading={save.isPending && save.variables === "keep"}
            disabled={save.isPending}
          >
            {t(
              merge
                ? "data.sharedSecurity.keepApart"
                : question.stored === null
                  ? "data.sharedSecurity.keepUnknown"
                  : "data.sharedSecurity.keep",
              values,
            )}
          </ActionButton>
        </Buttons>
        <Failed error={save.error} />
      </>
    );
  }
  // (a security stored without a symbol has its ISIN in the symbol's place: said once)
  const numbers = [...new Set([question.tase_number, question.isin, question.symbol])].filter(
    (n) => n !== null,
  );
  const why = t(merge ? "data.sharedSecurity.whyMerge" : "data.sharedSecurity.why", values);
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.sharedSecurity.kind")}
      question={t(
        merge
          ? "data.sharedSecurity.questionMerge"
          : question.stored === null
            ? "data.sharedSecurity.questionUnknown"
            : "data.sharedSecurity.question",
        values,
      )}
      why={
        <>
          {numbers.length > 0 && (
            <>
              <bdi>{numbers.join(" · ")}</bdi>
              <br />
            </>
          )}
          {hosted ? `${why} ${t("data.currency.anyPortfolio")}` : why}
        </>
      }
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

/** A value someone suggests for a security that every portfolio shares: take it, or decline it. */
function SuggestionCard({ item, answer, onAnswer }: CardProps<"suggestion">) {
  const { t } = useTranslation();
  const { question } = item;
  const save = useAnswerSuggestion(question);
  const undo = useUndoSuggestionAnswer();
  const shown = useShownName();
  const factText = useFactText();
  const { field, stored, far_from: far } = question;
  const decide = (choice: "accept" | "decline") => () => {
    save.mutate(choice, {
      onSuccess: () => {
        onAnswer({ type: "confirmed", accepted: choice === "accept" });
      },
    });
  };
  const values = {
    security: isolate(shown(question)),
    field: t(`suggestions.fields.${field}`),
    suggested: isolate(factText(field, question.suggested)),
    stored: stored ? isolate(factText(field, stored)) : "",
  };
  const said = answer?.type === "confirmed" ? answer.accepted : undefined;
  // (a security stored without a symbol has its ISIN in the symbol's place: said once)
  const numbers = [...new Set([question.tase_number, question.isin, question.symbol])].filter(
    (n) => n !== null,
  );
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.suggested.kind")}
      question={t(
        field === "no_ticker"
          ? "data.suggested.questionNoTicker"
          : stored
            ? "data.suggested.question"
            : "data.suggested.questionUnknown",
        values,
      )}
      why={
        <>
          {numbers.length > 0 && (
            <>
              <bdi>{numbers.join(" · ")}</bdi>
              <br />
            </>
          )}
          {t("data.suggested.why")}
        </>
      }
      open={isOpen(answer)}
    >
      {said !== undefined ? (
        <>
          <Done
            good={said}
            onChange={() => {
              undo.mutate(question.id, {
                onSuccess: () => {
                  onAnswer(undefined);
                },
              });
            }}
            pending={undo.isPending}
          >
            {t(said ? "data.suggested.accepted" : "data.suggested.declined", values)}
          </Done>
          <Failed error={undo.error} />
        </>
      ) : (
        <>
          <SourceLinks links={question.links} />
          {far && (
            <Text fz={14} fw={600} c={token("warn")}>
              {t("data.suggested.far", {
                nearest: isolate(
                  factText("price", {
                    value: far.close,
                    day: far.date,
                    unit: far.unit,
                    currency: far.currency,
                  }),
                ),
              })}
            </Text>
          )}
          {field === "ticker" && stored && (
            <Text fz={14} c={token("warn")}>
              {t("security.pricesGoUnlessSame")}
            </Text>
          )}
          <Buttons>
            <ActionButton
              primary
              onClick={decide("accept")}
              loading={save.isPending && save.variables === "accept"}
              disabled={save.isPending}
            >
              {t("data.suggested.accept")}
            </ActionButton>
            <ActionButton
              onClick={decide("decline")}
              loading={save.isPending && save.variables === "decline"}
              disabled={save.isPending}
            >
              {t("data.suggested.decline")}
            </ActionButton>
          </Buttons>
          <Failed error={save.error} />
        </>
      )}
    </QuestionCard>
  );
}

/** A raw Hebrew name inside a translated sentence: isolated, so it doesn't reorder its neighbours. */
export function isolate(name: string): string {
  return `\u2068${name}\u2069`;
}

function TrackCard({ item, answer, onAnswer, lookups, canManage }: CardProps<"track">) {
  const { t } = useTranslation();
  const answerLink = useAnswerTrackLink();
  const undo = useUndoTrackLink();
  const { link } = item;
  const [chosen, setChosen] = useState<number | null>(null);
  const account = accountName(lookups, link.account_id);
  const nameOf = (id: number | null): string =>
    id === null ? "" : (link.candidates.find((c) => c.track_id === id)?.name ?? String(id));
  const suggested = link.suggested_id;
  const save = (trackId: number | null) => {
    answerLink.mutate(
      { accountId: link.account_id, trackId },
      {
        onSuccess: () => {
          onAnswer({ type: "confirmed", trackId });
        },
      },
    );
  };
  let body: ReactNode;
  if (answer?.type === "confirmed") {
    const trackId = answer.trackId ?? null;
    const fresh = lookups.tracks.get(link.account_id);
    // Linked, but the track has no return after the latest report yet: nothing to estimate.
    const noData = trackId !== null && fresh?.linked_id === trackId && fresh.estimate === null;
    const text =
      trackId === null
        ? t("data.track.doneNone", { account })
        : t(noData ? "data.track.doneNoData" : "data.track.done", {
            account,
            track: isolate(nameOf(trackId)),
          });
    body = (
      <>
        <Done
          good
          pending={undo.isPending}
          onChange={
            canManage
              ? () => {
                  undo.mutate(link.account_id, {
                    onSuccess: () => {
                      onAnswer(undefined);
                    },
                  });
                }
              : undefined
          }
        >
          {text}
        </Done>
        <Failed error={undo.error} />
      </>
    );
  } else if (!canManage) {
    body = <ReadOnly />;
  } else {
    body = (
      <>
        <NativeSelect
          label={t("data.track.which")}
          value={chosen === null ? "" : String(chosen)}
          onChange={(e) => {
            setChosen(e.currentTarget.value ? Number(e.currentTarget.value) : null);
          }}
          data={[
            { value: "", label: t("data.track.choose") },
            ...link.candidates.map((c) => ({
              value: String(c.track_id),
              label: c.last_month
                ? t("data.track.option", {
                    name: c.name ?? String(c.track_id),
                    month: formatMonth(c.last_month),
                  })
                : (c.name ?? String(c.track_id)),
            })),
          ]}
          size="md"
        />
        <Buttons>
          {suggested !== null && (
            <ActionButton
              primary
              loading={answerLink.isPending}
              onClick={() => {
                save(suggested);
              }}
            >
              {t("data.track.yes", { track: isolate(nameOf(suggested)) })}
            </ActionButton>
          )}
          <ActionButton
            primary={suggested === null}
            disabled={chosen === null}
            loading={answerLink.isPending}
            onClick={() => {
              if (chosen !== null) save(chosen);
            }}
          >
            {t("data.questions.save")}
          </ActionButton>
          <ActionButton
            onClick={() => {
              save(null);
            }}
          >
            {t("data.track.none")}
          </ActionButton>
          <ActionButton
            onClick={() => {
              onAnswer({ type: "later" });
            }}
          >
            {t("data.questions.later")}
          </ActionButton>
        </Buttons>
        {answer?.type === "later" && (
          <Text fz={13} c={token("muted")}>
            {t("data.track.laterNote")}
          </Text>
        )}
        <Failed error={answerLink.error} />
      </>
    );
  }
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.track.kind")}
      question={<QuestionText item={item} lookups={lookups} />}
      raw={rawOf(item)}
      why={
        link.answered
          ? t("data.track.reask")
          : link.report_name === null
            ? t("data.track.whyNoName")
            : t("data.track.why", { year: link.report_year ?? "" })
      }
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

function ClosedCard({ item, answer, onAnswer, lookups, canManage }: CardProps<"closed">) {
  const { t } = useTranslation();
  const save = useAnswerClosed();
  const undo = useUndoClosed();
  const { closed } = item;
  const account = isolate(accountName(lookups, closed.account_id));
  const date = formatDate(closed.data_as_of);
  const answer_ = (yes: boolean) => {
    save.mutate(
      { accountId: closed.account_id, closed: yes, dataAsOf: closed.data_as_of },
      {
        onSuccess: () => {
          onAnswer({ type: "confirmed", closed: yes });
        },
      },
    );
  };
  let body: ReactNode;
  if (answer?.type === "confirmed") {
    body = (
      <>
        <Done
          good
          pending={undo.isPending}
          onChange={
            canManage
              ? () => {
                  undo.mutate(closed.account_id, {
                    onSuccess: () => {
                      onAnswer(undefined);
                    },
                  });
                }
              : undefined
          }
        >
          {t(answer.closed === true ? "data.closed.doneYes" : "data.closed.doneNo", {
            account,
            date,
          })}
        </Done>
        <Failed error={undo.error} />
      </>
    );
  } else if (!canManage) {
    body = <ReadOnly />;
  } else {
    body = (
      <>
        <Buttons>
          <ActionButton
            primary
            loading={save.isPending}
            onClick={() => {
              answer_(true);
            }}
          >
            {t("data.closed.yes")}
          </ActionButton>
          <ActionButton
            loading={save.isPending}
            onClick={() => {
              answer_(false);
            }}
          >
            {t("data.closed.no")}
          </ActionButton>
          <ActionButton
            onClick={() => {
              onAnswer({ type: "later" });
            }}
          >
            {t("data.questions.later")}
          </ActionButton>
        </Buttons>
        {answer?.type === "later" && (
          <Text fz={13} c={token("muted")}>
            {t("data.closed.laterNote")}
          </Text>
        )}
        <Failed error={save.error} />
      </>
    );
  }
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.closed.kind")}
      question={<QuestionText item={item} lookups={lookups} />}
      why={t("data.closed.why")}
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

function SameFundCard({ item, answer, onAnswer, canManage }: CardProps<"sameFund">) {
  const { t } = useTranslation();
  const save = useAnswerSameFund();
  const { question } = item;
  const nameOf = useSecurityName();
  const said = question.note.params;
  const names = {
    security: isolate(nameOf(said.security_id, String(said.security_name ?? ""))),
    other: isolate(nameOf(said.other_id, String(said.other_name ?? ""))),
  };
  const send = (same: boolean) => {
    save.mutate(
      { survivor_id: question.survivor_id, duplicate_id: question.duplicate_id, same },
      {
        onSuccess: () => {
          onAnswer({ type: "confirmed", sameFund: same });
        },
      },
    );
  };
  let body: ReactNode;
  if (answer?.type === "confirmed") {
    // Neither answer can be taken back: a yes has merged them, a no isn't asked again.
    body = (
      <Done good>
        {t(answer.sameFund === true ? "data.sameFund.doneYes" : "data.sameFund.doneNo", names)}
      </Done>
    );
  } else if (!canManage && !question.shared) {
    // A pair others hold too is an administrator's, whatever their role here.
    body = <ReadOnly />;
  } else {
    body = (
      <>
        <Buttons>
          <ActionButton
            primary
            loading={save.isPending}
            onClick={() => {
              send(true);
            }}
          >
            {t("data.sameFund.yes")}
          </ActionButton>
          <ActionButton
            loading={save.isPending}
            onClick={() => {
              send(false);
            }}
          >
            {t("data.sameFund.no")}
          </ActionButton>
          <ActionButton
            onClick={() => {
              onAnswer({ type: "later" });
            }}
          >
            {t("data.questions.later")}
          </ActionButton>
        </Buttons>
        {answer?.type === "later" && (
          <Text fz={13} c={token("muted")}>
            {t("data.sameFund.laterNote")}
          </Text>
        )}
        <Failed error={save.error} />
      </>
    );
  }
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.sameFund.kind")}
      question={<NoteText note={question.note} />}
      why={t(question.shared ? "data.sameFund.whyShared" : "data.sameFund.why")}
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

type FundHoldings = NonNullable<KindQuestion["holdings"]>;

/** What an answered mutual fund counts as in Allocation: not a question, only what tik knows. */
function FundHoldingsLine({
  holdings,
  securityId,
  title,
}: {
  holdings: FundHoldings;
  securityId: number;
  title: ReactNode;
}) {
  const { t, i18n } = useTranslation();
  const percent = usePercent();
  const notAdmin = useNotAdmin();
  const figures = (
    [
      ["stocks", holdings.stocks],
      ["bonds", holdings.bonds],
    ] as const
  ).flatMap(([cls, figure]) => (figure ? [{ cls, figure }] : []));
  const basisText = (figure: (typeof figures)[number]["figure"]) => {
    const basis = t(`fund.basis.${figure.basis}`);
    return figure.estimated ? t("data.whatKind.holdingsEstimated", { basis }) : basis;
  };
  const what = (f: (typeof figures)[number]) =>
    `${percent(f.figure.pct)} ${t(`classification.classLower.${f.cls}`)}`;
  const list = new Intl.ListFormat(i18n.language, { type: "conjunction" });
  const sameBasis = figures.every(
    (f) => basisText(f.figure) === basisText(figures[0]?.figure as never),
  );
  let text: string;
  if (holdings.asset_class !== null)
    text = t("data.whatKind.holdingsClass", {
      class: t(`classification.classLower.${holdings.asset_class}`),
    });
  else if (figures.length === 0) text = t("data.whatKind.holdingsUnknown");
  else if (sameBasis)
    text = t("data.whatKind.holdingsShared", {
      what: list.format(figures.map(what)),
      basis: basisText((figures[0] as (typeof figures)[number]).figure),
    });
  else
    text = t("data.whatKind.holdingsEach", {
      what: list.format(figures.map((f) => `${what(f)} (${basisText(f.figure)})`)),
    });
  // A bond figure alone splits nothing: without a stock figure the fund stays unclassified.
  if (holdings.asset_class === null && figures.length > 0 && holdings.stocks === null)
    text = `${text} ${t("data.whatKind.holdingsNoStocks")}`;
  const unknown = holdings.asset_class === null && figures.length === 0;
  // Fund details and the class are the administrator's to change (shared data): others may look.
  const link = notAdmin
    ? "data.whatKind.holdingsSee"
    : unknown
      ? "data.whatKind.holdingsTell"
      : "data.whatKind.holdingsEdit";
  return (
    <Text fz={13} c={token("muted")} data-fb="fund-holdings">
      {text}{" "}
      <SecurityLink id={securityId} title={title} section="fund">
        {t(link)}
      </SecurityLink>
    </Text>
  );
}

/** What a security is. An answer is only replaced by another, never taken back: by then nothing
 * else may say what the security is, and it wouldn't be asked again. */
function WhatKindCard({ item, answer, onAnswer, canManage }: CardProps<"whatKind">) {
  const { t } = useTranslation();
  const save = useAnswerKind();
  const [changing, setChanging] = useState(false);
  const { question } = item;
  const nameOf = useSecurityName();
  const said = question.note.params;
  // Bought abroad: answered first in the ticker question (FundFees.tsx), and changed here (#38).
  const foreign = question.note.code === "what_kind_foreign";
  const security = isolate(nameOf(said.security_id, String(said.security_name ?? "")));
  const given = answer?.type === "confirmed" ? answer.securityKind : undefined;
  // After a refusal, the answer that someone else gave meanwhile, read again: not this card's.
  const { questions, answered } = useKindQuestions();
  const latest = answered.find((q) => q.security_id === question.security_id);
  // Nobody's answer yet: the refresh found that it is a bond, for an administrator to correct (#494).
  const found = (latest ?? question).found;
  // That one, and one that several portfolios hold, are an administrator's, whatever their role here.
  const decides = canManage || question.shared || found;
  const current = (
    save.isError && latest ? latest.answer : (given ?? question.answer)
  ) as SecurityKindAnswer | null;
  // What a mutual fund holds, read again after every answer: only for a card that says "mutual fund".
  const holdings =
    current === "mutual_fund"
      ? ([...(questions ?? []), ...answered].find((q) => q.security_id === question.security_id)
          ?.holdings ?? null)
      : null;
  const holdingsLine = holdings && (
    <FundHoldingsLine holdings={holdings} securityId={question.security_id} title={security} />
  );
  let body: ReactNode;
  if (given !== undefined && !changing) {
    body = (
      <>
        <Done
          good
          onChange={
            decides
              ? () => {
                  setChanging(true);
                }
              : undefined
          }
        >
          {t("data.whatKind.done", { security, kind: t(`security.kinds.${given}`) })}
        </Done>
        {holdingsLine}
      </>
    );
  } else if (!decides) {
    body = <ReadOnly />;
  } else {
    body = (
      <>
        <Buttons>
          {SECURITY_KINDS.map((kind) => (
            <ActionButton
              key={kind}
              loading={save.isPending && save.variables.kind === kind}
              disabled={save.isPending}
              onClick={() => {
                save.mutate(
                  { security_id: question.security_id, kind, replaces: current },
                  {
                    onSuccess: () => {
                      setChanging(false);
                      onAnswer({ type: "confirmed", securityKind: kind });
                    },
                  },
                );
              }}
            >
              {t(`security.kinds.${kind}`)}
            </ActionButton>
          ))}
          {current === null && (
            <ActionButton
              onClick={() => {
                onAnswer({ type: "later" });
              }}
            >
              {t("data.questions.later")}
            </ActionButton>
          )}
        </Buttons>
        {current !== null && (
          <Text fz={13} c={token("muted")}>
            {t("data.whatKind.current", { kind: t(`security.kinds.${current}`) })}
          </Text>
        )}
        {holdingsLine}
        {answer?.type === "later" && (
          <Text fz={13} c={token("muted")}>
            {t("data.whatKind.laterNote")}
          </Text>
        )}
        <Failed error={save.error} />
      </>
    );
  }
  return (
    <QuestionCard
      id={item.id}
      kind={t("data.whatKind.kind")}
      question={<NoteText note={question.note} />}
      why={[
        t(
          found
            ? "data.whatKind.whyFound"
            : foreign
              ? "data.whatKind.whyForeign"
              : "data.whatKind.why",
        ),
        ...(question.shared ? [t("data.whatKind.shared")] : []),
      ].join(" ")}
      open={isOpen(answer)}
    >
      {body}
    </QuestionCard>
  );
}

function Card(props: {
  item: QuestionItem;
  answer: Answer | undefined;
  onAnswer: (answer: Answer | undefined) => void;
  lookups: Lookups;
  canManage: boolean;
}) {
  const { item, ...rest } = props;
  switch (item.kind) {
    case "quiet":
      return <QuietCard item={item} {...rest} />;
    case "split":
      return <SplitCard item={item} {...rest} />;
    case "pair":
      return <PairCard item={item} {...rest} />;
    case "cashPair":
      return <CashPairCard item={item} {...rest} />;
    case "arrival":
      return <ArrivalCard item={item} {...rest} />;
    case "unmatched":
      return <UnmatchedCard item={item} {...rest} />;
    case "action":
      return <ActionCard item={item} {...rest} />;
    case "currency":
      return <CurrencyCard item={item} {...rest} />;
    case "security":
      return <SecurityFactCard item={item} {...rest} />;
    case "suggestion":
      return <SuggestionCard item={item} {...rest} />;
    case "track":
      return <TrackCard item={item} {...rest} />;
    case "closed":
      return <ClosedCard item={item} {...rest} />;
    case "sameFund":
      return <SameFundCard item={item} {...rest} />;
    case "whatKind":
      return <WhatKindCard item={item} {...rest} />;
  }
}

/** Answers given earlier (not on this page now): each can be changed, which asks again. */
function EarlierAnswers({
  answered,
  quiet,
  splits,
  tracks,
  closed,
  facts,
  suggested,
  kinds,
  hidden,
  onUndone,
  lookups,
  canManage,
}: {
  answered: Answered[];
  quiet: QuietPeriod[];
  splits: SplitAnswer[];
  tracks: TrackLink[];
  closed: ClosedQuestion[];
  /** About shared securities: an administrator's, whatever their role in this portfolio. */
  facts: SecurityQuestion[];
  suggested: SuggestionQuestion[];
  kinds: KindQuestion[];
  /** Answers not to list: shown on a card above, or just taken back. */
  hidden: Set<string>;
  onUndone: (key: string) => void;
  lookups: Lookups;
  canManage: boolean;
}) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const [open, setOpen] = useState(false);
  const undoTransfer = useUndoTransfer();
  const undoQuiet = useUndoQuiet();
  const undoSplit = useUndoSplit();
  const undoTrack = useUndoTrackLink();
  const undoClosed = useUndoClosed();
  const undoSecurity = useUndoSecurityAnswer();
  const undoSuggestion = useUndoSuggestionAnswer();
  const factText = useFactText();
  const factValue = useFactValue();
  const nameOf = useSecurityName();
  const shown = useShownName();
  // The row whose answer is being changed: its button waits, and only its error shows.
  const [active, setActive] = useState<{
    key: string;
    kind: "quiet" | "split" | "transfer" | "track" | "closed" | "security" | "suggestion";
  } | null>(null);
  const transfers = answered.filter((a) => !hidden.has(transferKey(a.out_id)));
  const quiets = quiet.filter((q) => !hidden.has(quietKey(q)));
  const splitAnswers = splits.filter((s) => !hidden.has(splitKey(s)));
  // An answered link that isn't asked again (an open one is a card above).
  const links = tracks.filter((l) => l.answered && !l.open && !hidden.has(trackKey(l.account_id)));
  // An answered account, for the data it has now (newer data asks again, so it isn't listed).
  const accountsClosed = closed.filter(
    (c) => c.answer !== null && !hidden.has(closedKey(c.account_id)),
  );
  const securities = facts.filter((q) => !hidden.has(securityQuestionId(q.id)));
  const suggestions = suggested.filter((q) => !hidden.has(suggestionQuestionId(q.id)));
  const kindAnswers = kinds.filter((q) => !hidden.has(kindQuestionId(q.security_id)));
  const count =
    kindAnswers.length +
    transfers.length +
    quiets.length +
    splitAnswers.length +
    links.length +
    accountsClosed.length +
    securities.length +
    suggestions.length;
  if (count === 0) return null;
  const rows: {
    key: string;
    text: string;
    kind:
      "quiet" | "split" | "transfer" | "track" | "closed" | "security" | "suggestion" | "whatKind";
    /** An administrator's, whatever their role in this portfolio. */
    shared?: boolean;
    /** A line under the sentence: not a question. */
    extra?: ReactNode;
    undo: () => void;
  }[] = [
    ...kindAnswers.map((q) => ({
      key: kindQuestionId(q.security_id),
      kind: "whatKind" as const,
      shared: q.shared || q.found,
      extra:
        q.answer === "mutual_fund" && q.holdings ? (
          <FundHoldingsLine
            holdings={q.holdings}
            securityId={q.security_id}
            title={isolate(nameOf(q.security_id, String(q.note.params.security_name ?? "")))}
          />
        ) : undefined,
      text: t(q.found ? "data.whatKind.found" : "data.whatKind.done", {
        security: isolate(nameOf(q.security_id, String(q.note.params.security_name ?? ""))),
        kind: t(`security.kinds.${String(q.answer)}`),
      }),
      undo: () => {
        // Nothing is undone: its card opens, and the answer stays until another is picked.
        onUndone(kindQuestionId(q.security_id));
      },
    })),
    ...securities.map((q) => ({
      key: securityQuestionId(q.id),
      kind: "security" as const,
      shared: true,
      text: [
        t(
          q.status === "accepted"
            ? "data.sharedSecurity.accepted"
            : q.stored === null
              ? "data.sharedSecurity.refused"
              : "data.sharedSecurity.kept",
          {
            security: isolate(shown(q)),
            field: t(`securityFields.${q.field}`),
            reported: isolate(factValue(q.field, q.reported)),
            stored: isolate(factValue(q.field, q.stored ?? "")),
          },
        ),
        ...(q.settles_kind === null
          ? []
          : [
              t("data.sharedSecurity.alsoUndone", {
                kind: isolate(factValue("kind", q.settles_kind)),
              }),
            ]),
      ].join(" "),
      undo: () => {
        setActive({ key: securityQuestionId(q.id), kind: "security" });
        undoSecurity.mutate(q.id, {
          onSuccess: () => {
            onUndone(securityQuestionId(q.id));
          },
        });
      },
    })),
    ...suggestions.map((q) => ({
      key: suggestionQuestionId(q.id),
      kind: "suggestion" as const,
      shared: true,
      text: t(q.status === "accepted" ? "data.suggested.accepted" : "data.suggested.declined", {
        security: isolate(shown(q)),
        field: t(`suggestions.fields.${q.field}`),
        suggested: isolate(factText(q.field, q.suggested)),
      }),
      undo: () => {
        setActive({ key: suggestionQuestionId(q.id), kind: "suggestion" });
        undoSuggestion.mutate(q.id, {
          onSuccess: () => {
            onUndone(suggestionQuestionId(q.id));
          },
        });
      },
    })),
    ...accountsClosed.map((c) => ({
      key: closedKey(c.account_id),
      kind: "closed" as const,
      text: t(c.answer === "closed" ? "data.answered.closed" : "data.answered.keptOpen", {
        account: isolate(accountName(lookups, c.account_id)),
        date: formatDate(c.data_as_of),
      }),
      undo: () => {
        setActive({ key: closedKey(c.account_id), kind: "closed" });
        undoClosed.mutate(c.account_id, {
          onSuccess: () => {
            onUndone(closedKey(c.account_id));
          },
        });
      },
    })),
    ...links.map((l) => {
      const account = accountName(lookups, l.account_id);
      const name =
        l.candidates.find((c) => c.track_id === l.linked_id)?.name ??
        l.estimate?.track_name ??
        String(l.linked_id ?? "");
      return {
        key: trackKey(l.account_id),
        kind: "track" as const,
        text:
          l.linked_id === null
            ? t("data.answered.trackNone", { account })
            : t("data.answered.track", { account, track: isolate(name) }),
        undo: () => {
          setActive({ key: trackKey(l.account_id), kind: "track" });
          undoTrack.mutate(l.account_id, {
            onSuccess: () => {
              onUndone(trackKey(l.account_id));
            },
          });
        },
      };
    }),
    ...quiets.map((q) => ({
      key: quietKey(q),
      kind: "quiet" as const,
      text: t("data.answered.quiet", {
        account: accountName(lookups, q.account_id),
        start: formatDate(q.start),
        end: formatDate(q.end),
      }),
      undo: () => {
        setActive({ key: quietKey(q), kind: "quiet" });
        undoQuiet.mutate(q.id, {
          onSuccess: () => {
            onUndone(quietKey(q));
          },
        });
      },
    })),
    ...splitAnswers.map((s) => ({
      key: splitKey(s),
      kind: "split" as const,
      text: t(s.split ? "data.answered.splitYes" : "data.answered.splitNo", {
        security: isolate(nameOf(s.security_id, s.security_name)),
        account: accountName(lookups, s.account_id),
        start: formatDate(s.start),
        end: formatDate(s.end),
      }),
      undo: () => {
        setActive({ key: splitKey(s), kind: "split" });
        undoSplit.mutate(s.id, {
          onSuccess: () => {
            onUndone(splitKey(s));
          },
        });
      },
    })),
    ...transfers.map((a) => {
      const values = {
        quantity: a.quantity ? formatNumber(a.quantity, language, decimalsOf(a.quantity)) : "",
        security: a.security_id === null ? "" : securityName(lookups, a.security_id),
        date: formatDate(a.value_date),
        account: accountName(lookups, a.account_id),
        amount:
          a.amount && a.currency
            ? formatMoney(a.amount, a.currency, language, { amount: "single" })
            : "",
      };
      const cash = a.amount !== null && a.amount !== undefined;
      const forDeposit = a.outcome === "not_a_transfer" && a.deposit_date;
      const text = forDeposit
        ? t("data.answered.not_a_transfer_deposit", {
            ...values,
            account: accountName(lookups, a.deposit_account_id ?? null),
            depositDate: formatDate(a.deposit_date ?? ""),
            depositAmount:
              a.deposit_amount && a.currency
                ? formatMoney(a.deposit_amount, a.currency, language, { amount: "single" })
                : "",
          })
        : a.kind === "outcome" && a.outcome
          ? t(`data.answered.${a.outcome}`, values)
          : t(
              `data.answered.${cash ? "cashPair" : a.kind === "pair" ? "pair" : "arrival"}`,
              values,
            );
      return {
        key: transferKey(a.out_id),
        kind: "transfer" as const,
        text,
        undo: () => {
          setActive({ key: transferKey(a.out_id), kind: "transfer" });
          undoTransfer.mutate(a.out_id, {
            onSuccess: () => {
              onUndone(transferKey(a.out_id));
            },
          });
        },
      };
    }),
  ];
  return (
    <Stack gap={8}>
      <UnstyledButton
        onClick={() => {
          setOpen((v) => !v);
        }}
        aria-expanded={open}
        style={{ alignSelf: "flex-start", minHeight: 44, color: token("link"), fontSize: 14 }}
      >
        {open ? t("data.answered.hide") : t("data.answered.show", { count })}
      </UnstyledButton>
      {open && (
        <Box
          component="ul"
          aria-label={t("data.answered.title")}
          style={{
            listStyle: "none",
            margin: 0,
            padding: 0,
            display: "flex",
            flexDirection: "column",
            gap: 8,
          }}
        >
          {rows.map((row) => (
            <li
              key={row.key}
              style={{
                display: "flex",
                flexWrap: "wrap",
                alignItems: "center",
                justifyContent: "space-between",
                gap: 8,
                background: token("card"),
                borderRadius: 14,
                padding: "8px 14px",
                fontSize: 14,
              }}
            >
              <span style={{ flex: "1 1 240px" }}>{row.text}</span>
              {row.extra && <div style={{ flexBasis: "100%", order: 2 }}>{row.extra}</div>}
              {(canManage || row.shared === true) && (
                <ActionButton
                  variant="subtle"
                  onClick={row.undo}
                  loading={
                    active?.key === row.key &&
                    (row.kind === "quiet"
                      ? undoQuiet.isPending
                      : row.kind === "split"
                        ? undoSplit.isPending
                        : row.kind === "track"
                          ? undoTrack.isPending
                          : row.kind === "closed"
                            ? undoClosed.isPending
                            : row.kind === "security"
                              ? undoSecurity.isPending
                              : row.kind === "suggestion"
                                ? undoSuggestion.isPending
                                : undoTransfer.isPending)
                  }
                  c={token("link")}
                  td="underline"
                >
                  {t("data.questions.changeAnswer")}
                </ActionButton>
              )}
            </li>
          ))}
        </Box>
      )}
      <Failed
        error={
          active &&
          (active.kind === "quiet"
            ? undoQuiet.error
            : active.kind === "split"
              ? undoSplit.error
              : active.kind === "track"
                ? undoTrack.error
                : active.kind === "closed"
                  ? undoClosed.error
                  : active.kind === "security"
                    ? undoSecurity.error
                    : active.kind === "suggestion"
                      ? undoSuggestion.error
                      : undoTransfer.error)
        }
      />
    </Stack>
  );
}

function transferKey(outId: number): string {
  return `out-${String(outId)}`;
}

function trackKey(accountId: number): string {
  return `track-${String(accountId)}`;
}

function closedKey(accountId: number): string {
  return `closed-${String(accountId)}`;
}

function quietKey(q: { account_id: number; start: string; end: string }): string {
  return `q-quiet-${String(q.account_id)}-${q.start}-${q.end}`;
}

/** A split question's id (and its answer's key): the change of one security in one account. */
function splitKey(s: {
  account_id: number;
  security_id: number;
  start: string;
  end: string;
}): string {
  return `q-split-${String(s.account_id)}-${String(s.security_id)}-${s.start}-${s.end}`;
}

/** The key of the answer a card records: its quiet period, or its transfer out. */
function answerKey(item: QuestionItem): string | null {
  switch (item.kind) {
    case "quiet":
      return quietKey(item.quiet);
    case "split":
      return splitKey(item.split);
    case "pair":
    case "cashPair":
      return transferKey(item.pair.out_id);
    case "arrival":
      return item.arrivals[0] ? transferKey(item.arrivals[0].out_id) : null;
    case "unmatched":
      return transferKey(item.unmatched.out_id);
    case "track":
      return trackKey(item.link.account_id);
    case "closed":
      return closedKey(item.closed.account_id);
    case "security":
      return securityQuestionId(item.question.id);
    case "suggestion":
      return suggestionQuestionId(item.question.id);
    case "whatKind":
      return kindQuestionId(item.question.security_id);
    case "action":
    case "currency":
    case "sameFund":
      return null;
  }
}

function sameQuestion(one: QuestionItem, other: QuestionItem): boolean {
  const asks = (item: QuestionItem) => JSON.stringify(item.kind === "action" ? item.actions : item);
  return asks(one) === asks(other);
}

export function QuestionsSection() {
  const { t } = useTranslation();
  const phone = useMediaQuery(PHONE_QUERY, false, { getInitialValueInEffect: false });
  const { canManage } = usePortfolioScope();
  const quiet = useQuietSuggestions();
  const confirmedQuiet = useConfirmedQuiet();
  const splits = useSplitQuestions();
  const transfers = useTransferSuggestions();
  const staged = useStagedPreviews();
  const accounts = useAccounts();
  const securities = useSecurities();
  const currencies = useCurrencyQuestions();
  const facts = useSecurityQuestions();
  const suggested = useSuggestionQuestions();
  const health = useAccountsHealth();
  const tracks = useTrackLinks();
  const closedAccounts = useClosedQuestions();
  const sameFunds = useSameFundQuestions();
  const kinds = useKindQuestions();
  // The same count as Data's badge in the header (and Home's).
  const open = useOpenQuestions();
  const proposals = useProposals();
  const approve = useApproveProposals();
  const decline = useDeclineProposal();
  const [refused, setRefused] = useState<Refused[]>([]);
  const [answers, setAnswers] = useState<Record<string, Answer>>({});
  // Answered cards stay, showing what was recorded, after the suggestion leaves the list.
  const [kept, setKept] = useState<QuestionItem[]>([]);
  const [undone, setUndone] = useState<Set<string>>(new Set());

  const loading =
    quiet.isLoading ||
    transfers.isLoading ||
    staged.isLoading ||
    currencies.isLoading ||
    facts.isLoading ||
    suggested.isLoading;
  const failed =
    quiet.isError ||
    transfers.isError ||
    staged.isError ||
    splits.isError ||
    currencies.isError ||
    facts.isError ||
    suggested.isError;
  const items = questionItems(
    quiet.data ?? [],
    transfers.data?.pairs ?? [],
    transfers.data?.arrivals ?? [],
    transfers.data?.unmatched ?? [],
    staged.imports,
    currencies.questions,
    transfers.data?.cash_pairs ?? [],
    tracks.data ?? [],
    closedAccounts.data ?? [],
    facts.questions,
    splits.data?.questions ?? [],
    sameFunds.questions ?? [],
    // An answer being changed is a card again, from the earlier ones below.
    [
      ...(kinds.questions ?? []),
      ...kinds.answered.filter((q) => undone.has(kindQuestionId(q.security_id))),
    ],
    suggested.questions,
  );
  const listed = new Set(items.map((i) => i.id));
  const shown = [...items, ...kept.filter((i) => !listed.has(i.id))];

  const lookups: Lookups = {
    accounts: new Map((accounts.data ?? []).map((a) => [a.id, a])),
    securities: new Map((securities.data ?? []).map((s) => [s.id, s])),
    health: new Map((health.data ?? []).map((h) => [h.account_id, h])),
    tracks: new Map((tracks.data ?? []).map((l) => [l.account_id, l])),
  };

  const waiting = (proposals.data ?? []).map((proposal) => ({
    proposal,
    item: itemOf(proposal, staged.imports),
  }));
  const decide = {
    approve: (chosen: Chosen[]) => {
      approve.mutate(chosen, {
        onSuccess: ({ approved, not_approved }) => {
          for (const { proposal, item } of waiting) {
            const given = toAnswer(proposal);
            if (item && given && approved.includes(proposal.id)) answer(item)(given);
          }
          setRefused(
            not_approved.flatMap(({ id, code }) => {
              const found = waiting.find(({ proposal }) => proposal.id === id);
              return found ? [{ ...found, code }] : [];
            }),
          );
        },
      });
    },
    decline: (proposal: Proposal) => {
      decline.mutate(proposal.id);
    },
    approving: approve.isPending ? approve.variables.map((p) => p.id) : [],
    declining: decline.isPending ? decline.variables : null,
  };
  const questionOf = (item: QuestionItem) => {
    const raw = rawOf(item);
    return (
      <>
        <QuestionText item={item} lookups={lookups} />
        {raw !== undefined && (
          <>
            {" "}
            <bdi style={{ color: token("muted") }}>{raw}</bdi>
          </>
        )}
      </>
    );
  };
  /** Beside its card only where the card asks just what the assistant was asked. */
  const suggestedFor = (item: QuestionItem) =>
    waiting.find((w) => w.item?.id === item.id && sameQuestion(w.item, item));
  const suggestionFor = (item: QuestionItem) => {
    const found = suggestedFor(item);
    return found ? (
      <Suggestion proposal={found.proposal} lookups={lookups} decide={canManage ? decide : null} />
    ) : null;
  };

  const answer = (item: QuestionItem) => (value: Answer | undefined) => {
    setAnswers((prev) =>
      Object.fromEntries([
        ...Object.entries(prev).filter(([id]) => id !== item.id),
        ...(value ? [[item.id, value] as const] : []),
      ]),
    );
    const key = answerKey(item);
    if (value?.type === "confirmed") {
      // Once, however many times its answer is changed on the card.
      setKept((prev) => [...prev.filter((k) => k.id !== item.id), item]);
      if (key) setUndone((prev) => new Set([...prev].filter((k) => k !== key)));
    }
    if (value === undefined && answers[item.id]?.type === "confirmed") {
      // A changed answer: the question comes back from the API, not from what was kept, and
      // the answer isn't listed below while the lists refetch.
      setKept((prev) => prev.filter((k) => k.id !== item.id));
      if (key) undo(key);
    }
  };
  const undo = (key: string) => {
    setUndone((prev) => new Set([...prev, key]));
  };

  // Answers shown on a card here, or just taken back, aren't listed below.
  const hidden = new Set([
    ...undone,
    ...shown.flatMap((i) => {
      const key = answerKey(i);
      return answers[i.id]?.type === "confirmed" && key ? [key] : [];
    }),
  ]);

  let content: ReactNode;
  if (loading) {
    content = (
      <SimpleGrid cols={phone ? 1 : 2} spacing={16}>
        <Skeleton h={180} radius={20} />
        <Skeleton h={180} radius={20} />
      </SimpleGrid>
    );
  } else if (failed) {
    content = (
      <Note tone="loss" role="alert">
        {t("data.questions.loadError")}
      </Note>
    );
  } else if (shown.length === 0) {
    content = (
      <Box style={{ background: token("card"), borderRadius: 20, padding: "18px 22px" }}>
        <Text fz={15}>{t("data.questions.none")}</Text>
        <Text fz={14} c={token("muted")}>
          {t("data.questions.noneNext")}
        </Text>
      </Box>
    );
  } else {
    content = (
      <SimpleGrid cols={phone ? 1 : 2} spacing={16}>
        {shown.map((item) => (
          <Suggested.Provider key={item.id} value={suggestionFor(item)}>
            <Card
              item={item}
              answer={answers[item.id]}
              onAnswer={answer(item)}
              lookups={lookups}
              canManage={canManage}
            />
          </Suggested.Provider>
        ))}
      </SimpleGrid>
    );
  }

  return (
    <Box component="section" data-fb="questions" aria-labelledby="q-title">
      <Stack gap={12}>
        <Box style={{ display: "flex", flexWrap: "wrap", alignItems: "baseline", gap: "6px 12px" }}>
          <Title id="q-title" order={2} fz={19} fw={600}>
            {t("data.questions.title")}
          </Title>
          {!loading && !failed && open !== null && (
            <Text role="status" fz={14} c={token("muted")}>
              {open === 0 ? t("data.questions.noneOpen") : t("nav.openQuestions", { count: open })}
            </Text>
          )}
        </Box>
        {!loading && !failed && canManage && (
          <SuggestedAnswers
            waiting={waiting}
            refused={refused}
            questionOf={questionOf}
            onCard={(p) =>
              p.file
                ? // Its file's card, which is one closed line when many wait.
                  staged.imports.length <= OPEN_CARDS &&
                  staged.imports.some((imp) => imp.id === p.file?.import_id)
                : shown.some((item) => suggestedFor(item)?.proposal === p)
            }
            lookups={lookups}
            decide={decide}
            error={approve.error ?? decline.error}
          />
        )}
        {content}
        {!loading && !failed && (
          <EarlierAnswers
            answered={transfers.data?.answered ?? []}
            quiet={confirmedQuiet.data ?? []}
            splits={splits.data?.answered ?? []}
            tracks={tracks.data ?? []}
            closed={closedAccounts.data ?? []}
            facts={facts.answered}
            suggested={suggested.answered}
            kinds={kinds.answered}
            hidden={hidden}
            onUndone={undo}
            lookups={lookups}
            canManage={canManage}
          />
        )}
      </Stack>
    </Box>
  );
}

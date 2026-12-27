import { Box, Checkbox, Stack, Text } from "@mantine/core";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";

import { useSecurityName } from "../../analytics/securityNames";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatDate, formatMoney, formatMonth, formatNumber } from "../../lib/format";
import { token } from "../../theme/theme";
import { NadlanLink } from "../realEstate/NadlanLink";
import { Movement } from "./AddedBatch";
import {
  type Account,
  type Chosen,
  type Import,
  type Proposal,
  useApproveProposals,
  useDeclineProposal,
  usePortfolioScope,
  useProposals,
} from "./dataApi";
import { useMonthsText } from "./MortgageNotices";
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
import { ActionButton, ErrorNote, Note, Panel, SectionTitle } from "./ui";

// What members' assistants suggest (docs/plan/21-connector-for-ai-assistants.md, "Proposed
// answers", "A new property and its details" and "A new account"): on the question's own card, and all
// together with a checkbox each. The reason and the source are the assistant's words: shown as plain text, never as a link.

interface Waiting {
  proposal: Proposal;
  /** Its question as a card's; null for tags, a property and an account, and for a file not listed yet. */
  item: QuestionItem | null;
}

/** One that couldn't be approved, as it was shown, and why. */
export type Refused = Waiting & { code: string };

export interface Decide {
  approve: (chosen: Chosen[]) => void;
  decline: (proposal: Proposal) => void;
  approving: number[];
  declining: number | null;
}

/** None of the question cards shows it: tags, a new name, notices to stop suggesting, a new property
 * or account or a property's details, or value, which are no question of tik's, what a waiting file
 * asks, which its own card shows, and an address, which the property's own card asks about. */
const isApart = (p: Proposal) =>
  Boolean(
    p.tags ??
    p.tag_name ??
    p.portfolio ??
    p.notices ??
    p.address ??
    p.new_property ??
    p.details ??
    p.value_correction ??
    p.new_account ??
    p.file,
  );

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
  if (isApart(p)) return null;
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
  const { language } = useLanguage();
  const ofFile = ({ answer: a }: Proposal): string => {
    const on = (day: string | null | undefined) => isolate(formatDate(day ?? ""));
    if (a.answer === "account") return isolate(accountName(lookups, a.account_id ?? null));
    if (a.answer === "new") {
      const name = isolate(a.name ?? "");
      return a.account_kind
        ? t("data.proposals.file.newOfKind", { name, kind: t(`data.kinds.${a.account_kind}`) })
        : t("data.proposals.file.new", { name });
    }
    if (a.answer === "period")
      return t("data.proposals.file.period", { from: on(a.start), to: on(a.end) });
    if (a.answer === "date") return on(a.day);
    // In the words of the buttons beside the file's row.
    if (a.answer === "same") return t("data.added.yesSame");
    if (a.answer === "different") return t("data.added.noDifferent");
    return (a.row_days ?? [])
      .map((r) =>
        t("data.proposals.file.row", {
          action: isolate(r.raw_action),
          amount: isolate(formatNumber(r.amount, language, 2)),
          day: on(r.day),
        }),
      )
      .join(" · ");
  };
  return (p) => {
    const { answer, track_id, account_id, types, tags } = p.answer;
    if (p.tags) {
      const list = new Intl.ListFormat(i18n.language, { type: "conjunction" });
      return t("data.proposals.tags", { tags: list.format(tags.map(isolate)) });
    }
    if (p.tag_name)
      return t("data.proposals.tagName.rename", { name: isolate(p.tag_name.proposed) });
    if (p.portfolio) return t("data.proposals.portfolio.change");
    if (p.notices) return t("data.proposals.notices.stop");
    if (p.address) return t(`data.proposals.address.answers.${answer}`);
    if (p.new_property) return t("data.proposals.home.add");
    if (p.details) return t("data.proposals.home.change");
    if (p.value_correction) return t("data.proposals.home.correct");
    if (p.new_account) return t("data.proposals.account.add");
    if (p.file) return ofFile(p);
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

type HomeValue = NonNullable<Proposal["new_property"]>["first_value"];

/** A property's dated value in one line. */
function useValueText(): (value: HomeValue, currency: string) => string {
  const { t } = useTranslation();
  const { language } = useLanguage();
  return (v, currency) =>
    t("data.proposals.home.valueOn", {
      kind: t(`realEstate.values.kinds.${v.kind}`),
      amount: isolate(formatMoney(v.amount, currency, language, { amount: "single" })),
      day: isolate(v.month_only ? formatMonth(v.date) : formatDate(v.date)),
    });
}

/** A house-price index as it is named here: an American area by its own name. */
function useIndexText(): (index: string) => string {
  const { t } = useTranslation();
  return (index) =>
    index === "national" || index === "district"
      ? t(`data.proposals.home.indices.${index}`)
      : isolate(index);
}

/** What a new property would be, as its form has it. */
function NewHome({ home }: { home: NonNullable<Proposal["new_property"]> }) {
  const { t } = useTranslation();
  const indexText = useIndexText();
  const valueText = useValueText();
  const area =
    home.area_sqm === null ? null : t("data.proposals.home.sqm", { area: isolate(home.area_sqm) });
  const mortgage = home.has_mortgage === null ? "unknown" : home.has_mortgage ? "yes" : "no";
  return (
    <>
      <Line label={t("data.proposals.home.where")}>
        {[home.street, home.city]
          .filter((part) => part !== null)
          .concat(t(`realEstate.form.countries.${home.country}`))
          .map(isolate)
          .join(", ")}
      </Line>
      {area && <Line label={t("data.proposals.home.fields.area_sqm")}>{area}</Line>}
      <Line label={t("data.proposals.home.fields.occupancy")}>
        {t(`realEstate.use.${home.occupancy}`)}
      </Line>
      <Line label={t("data.proposals.home.fields.has_mortgage")}>
        {t(`realEstate.form.mortgages.${mortgage}`)}
      </Line>
      <Line label={t("data.proposals.home.start")}>
        {valueText(home.first_value, home.currency)}
      </Line>
      {home.house_price_index !== null && (
        <Line label={t("data.proposals.home.fields.index_series")}>
          {indexText(home.house_price_index)}
        </Line>
      )}
      {home.land_parcel !== null && (
        <Line label={t("data.proposals.home.fields.land_parcel")}>{isolate(home.land_parcel)}</Line>
      )}
      {home.nadlan_url !== null && (
        <Line label={t("data.proposals.home.fields.nadlan_page")}>
          {isolate(home.nadlan_url)} <NadlanLink url={home.nadlan_url} />
        </Line>
      )}
    </>
  );
}

/** What a new account would be. */
function NewAccount({ account }: { account: NonNullable<Proposal["new_account"]> }) {
  const { t } = useTranslation();
  return (
    <>
      <Line label={t("data.proposals.account.institution")}>
        {t(`data.institutions.${account.institution}`)}
      </Line>
      <Line label={t("data.proposals.account.kind")}>{t(`data.kinds.${account.kind}`)}</Line>
      <Line label={t("data.proposals.account.number")}>
        {account.number === null ? t("data.proposals.account.noNumber") : isolate(account.number)}
      </Line>
    </>
  );
}

/** Each detail as it is suggested, beside what it is now. */
function HomeChanges({ details }: { details: NonNullable<Proposal["details"]> }) {
  const { t } = useTranslation();
  const indexText = useIndexText();
  type Field = (typeof details.changes)[number]["field"];
  const worded = (field: Field, value: string | null) => {
    if (value === null)
      return t(
        field === "index_series" || field === "nadlan_page"
          ? `data.proposals.home.none.${field}`
          : "data.proposals.home.unknown",
      );
    if (field === "index_series") return indexText(value);
    if (field === "occupancy") return t(`realEstate.use.${value}`);
    if (field === "has_mortgage")
      return t(`realEstate.form.mortgages.${value === "true" ? "yes" : "no"}`);
    if (field === "area_sqm") return t("data.proposals.home.sqm", { area: isolate(value) });
    return isolate(value);
  };
  return details.changes.map(({ field, now, proposed }) => (
    <Line key={field} label={t(`data.proposals.home.fields.${field}`)}>
      {t("data.proposals.home.instead", {
        proposed: worded(field, proposed),
        now: worded(field, now),
      })}{" "}
      {field === "nadlan_page" && <NadlanLink url={proposed} />}
    </Line>
  ));
}

/** The saved value, and as it is suggested. */
function Correction({ of }: { of: NonNullable<Proposal["value_correction"]> }) {
  const { t } = useTranslation();
  const valueText = useValueText();
  return (
    <>
      <Line label={t("data.proposals.home.valueNow")}>{valueText(of.now, of.currency)}</Line>
      <Line label={t("data.proposals.home.valueProposed")}>
        {valueText(of.proposed, of.currency)}
      </Line>
    </>
  );
}

/** The portfolio's own name or language as it is suggested, beside what it is now. */
function PortfolioChanges({ of }: { of: NonNullable<Proposal["portfolio"]> }) {
  const { t } = useTranslation();
  return of.changes.map(({ field, now, proposed }) => {
    const worded = (value: string) =>
      field === "language" ? t(`data.proposals.portfolio.languages.${value}`) : isolate(value);
    return (
      <Line key={field} label={t(`data.proposals.portfolio.fields.${field}`)}>
        {t("data.proposals.home.instead", { proposed: worded(proposed), now: worded(now) })}
      </Line>
    );
  });
}

/** The address as the property has it, and what was found for it. */
function Address({ of }: { of: NonNullable<Proposal["address"]> }) {
  const { t } = useTranslation();
  return (
    <>
      <Line label={t("data.proposals.address.typed")}>{isolate(of.address)}</Line>
      {of.matched !== null && (
        <Line label={t("data.proposals.address.found")}>{isolate(of.matched)}</Line>
      )}
    </>
  );
}

/** What approving it does, as keys of `data.proposals.effects`. */
function effectsOf(p: Proposal): string[] {
  if (p.portfolio) return p.portfolio.changes.map((c) => `portfolio_${c.field}`);
  return [effectOf(p), ...alsoOf(p)];
}

function effectOf(p: Proposal): string {
  if (p.address) return `address_${p.answer.answer}`;
  if (p.security_kind) return "kind";
  if (p.file?.of_property) return "file_property";
  if (p.file?.number != null && p.answer.answer === "account") return "file_account_number";
  if (p.file?.pair) return `file_row_${p.answer.answer}`;
  if (p.file) return `file_${p.file.asks}`;
  if (p.new_property) {
    const { country, city, house_price_index } = p.new_property;
    if (house_price_index !== null) return "new_property_index";
    return city !== null && country === "IL" ? "new_property" : "new_property_no_index";
  }
  if (p.details && p.details.house_price_index !== null) return "details_index";
  if (p.details?.country === "IL" && p.details.changes.some((c) => c.field === "city"))
    return "details_city";
  if (p.value_correction) {
    const { now, proposed } = p.value_correction;
    const same =
      now.date === proposed.date &&
      now.month_only === proposed.month_only &&
      now.kind === proposed.kind &&
      now.amount === proposed.amount;
    return same ? "correct_value_same" : "correct_value";
  }
  return p.answer.answer;
}

/** What else it does, said beside the rest: a change of use changes the returns, and without a
 * purchase what was typed about it goes. */
const alsoOf = (p: Proposal): string[] => {
  const c = p.value_correction;
  if (c?.now.kind === "purchase" && c.proposed.kind !== "purchase")
    return ["correct_value_no_purchase"];
  return (p.details?.changes ?? [])
    .filter((d) => d.field === "occupancy")
    .map((d) => (d.proposed === "lived_in" ? "details_lived_in" : "details_rented"));
};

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
  const indexText = useIndexText();
  const monthsText = useMonthsText();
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
      {p.portfolio && <PortfolioChanges of={p.portfolio} />}
      {p.notices && (
        <Line label={t("data.proposals.notices.months")}>{monthsText(p.notices.months)}</Line>
      )}
      {p.address && <Address of={p.address} />}
      {p.new_property && <NewHome home={p.new_property} />}
      {p.details && <HomeChanges details={p.details} />}
      {p.value_correction && <Correction of={p.value_correction} />}
      {p.new_account && <NewAccount account={p.new_account} />}
      <Line label={t("data.proposals.reason")}>
        <bdi>{p.reason}</bdi>
      </Line>
      <Line label={t("data.proposals.source")}>
        <bdi>{p.source}</bdi>
      </Line>
      <Line label={t("data.proposals.effect")}>
        {effectsOf(p)
          .map((key) =>
            t(`data.proposals.effects.${key}`, {
              number: isolate(p.file?.number ?? ""),
              index: indexText(p.details?.house_price_index ?? ""),
            }),
          )
          .join(" ")}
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

type Pair = NonNullable<NonNullable<Proposal["file"]>["pair"]>;

/** A manual file's row and the added one it looks like, where the file's card isn't there to say. */
function RowPair({ of }: { of: Pair }) {
  const { t } = useTranslation();
  return (
    <Stack gap={2}>
      <Line label={t("data.proposals.file.inFile")}>
        <Movement of={of.row} />
      </Line>
      <Line label={t("data.proposals.file.added", { source: isolate(of.other.source) })}>
        <Movement of={of.other} />
      </Line>
    </Stack>
  );
}

const NO_ACCOUNTS = new Map<number, Account>();

/** On the card of a file that waits, beside what it asks. `pair`: of which row, and which added one
 * (its `key`), when that is what is asked. */
export function FileSuggestion({
  importId,
  asks,
  accounts = NO_ACCOUNTS,
  pair,
}: {
  importId: number;
  asks: NonNullable<Proposal["file"]>["asks"];
  accounts?: Map<number, Account>;
  pair?: { number: number; other: string };
}) {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const proposals = useProposals();
  const approve = useApproveProposals();
  const decline = useDeclineProposal();
  const found = proposals.data?.find(
    ({ file }) =>
      file?.import_id === importId &&
      file.asks === asks &&
      file.pair?.number === pair?.number &&
      file.pair?.other.key === pair?.other,
  );
  const why = approve.data?.not_approved[0]?.code;
  const lookups: Lookups = {
    accounts,
    securities: new Map(),
    health: new Map(),
    tracks: new Map(),
  };
  return (
    <>
      {found && (
        <Suggestion
          proposal={found}
          lookups={lookups}
          decide={
            canManage
              ? {
                  approve: (chosen) => {
                    approve.mutate(chosen);
                  },
                  decline: (p) => {
                    decline.mutate(p.id);
                  },
                  approving: approve.isPending ? approve.variables.map((p) => p.id) : [],
                  declining: decline.isPending ? decline.variables : null,
                }
              : null
          }
        />
      )}
      {why !== undefined && (
        <Note tone="warn" role="alert">
          {t(`data.errors.${why}`, { defaultValue: t("data.errors.question_closed") })}
        </Note>
      )}
      <ErrorNote error={approve.error ?? decline.error} />
    </>
  );
}

/** Those of the portfolio's that a new property or account may be, each as a key of the wording. */
function alikeOf(p: Proposal): { id: number; key: string; name: string; number: string }[] {
  const by = (named: boolean, other: boolean, word: string) =>
    named && other ? "both" : named ? "name" : word;
  const homes = (p.new_property?.alike ?? []).map((a) => ({
    id: a.account_id,
    key: `home.alike.${by(a.same_name, a.same_address, "address")}`,
    name: isolate(a.name),
    number: "",
  }));
  const accounts = (p.new_account?.alike ?? []).map((a) => ({
    id: a.account_id,
    key: `account.alike.${a.taken ? "taken" : by(a.same_name, a.like_number, "number")}`,
    name: isolate(a.name),
    number: isolate(a.number ?? ""),
  }));
  return [...homes, ...accounts];
}

/** One whose number another account has can't be added, whatever the person says. */
const isTaken = (p: Proposal) => p.new_account?.alike.some((a) => a.taken) ?? false;

const toggled = (key: string, on: boolean) => (prev: ReadonlySet<string>) => {
  const next = new Set(prev);
  if (on) next.add(key);
  else next.delete(key);
  return next;
};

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
  // The new properties and accounts that the person said are others than those they look like, the same way.
  const [others, setOthers] = useState<ReadonlySet<string>>(new Set());
  const listed = waiting.filter(({ proposal, item }) => item !== null || isApart(proposal));
  const asksIfSame = (p: Proposal) => alikeOf(p).length > 0;
  const chosen = listed
    .map((w) => w.proposal)
    .filter((p) => ticked.has(p.seen) && !isTaken(p) && (!asksIfSame(p) || others.has(p.seen)))
    .map((p): Chosen => ({ ...p, another: others.has(p.seen) }));
  const named = (p: Proposal): string | null =>
    p.tag_name
      ? t("data.proposals.tagName.question", { name: isolate(p.tag_name.now) })
      : p.portfolio
        ? t("data.proposals.portfolio.question", { name: isolate(p.portfolio.name) })
        : p.notices
          ? t("data.proposals.notices.question", { name: isolate(p.notices.name) })
          : p.address
            ? t("data.proposals.address.question", { name: isolate(p.address.name) })
            : null;
  const asks = ({ proposal, item }: Waiting): ReactNode => {
    const { tags, new_property, details, value_correction, new_account, file } = proposal;
    const name = named(proposal);
    if (name !== null) return name;
    return item
      ? questionOf(item)
      : new_property
        ? t("data.proposals.home.question", { name: isolate(new_property.name) })
        : details
          ? t("data.proposals.home.detailsQuestion", { name: isolate(details.name) })
          : value_correction
            ? t("data.proposals.home.valueQuestion", { name: isolate(value_correction.name) })
            : new_account
              ? t("data.proposals.account.question", { name: isolate(new_account.name) })
              : file
                ? t(`data.proposals.file.questions.${file.of_property ? "property" : file.asks}`, {
                    file: isolate(file.file_name),
                    number: file.pair?.number,
                  })
                : tags && (
                    <SecurityLink id={tags.security_id}>
                      {t("data.proposals.tagsQuestion", {
                        security: isolate(nameOf(tags.security_id, tags.security_name)),
                      })}
                    </SecurityLink>
                  );
  };
  return (
    <>
      {refused.length > 0 && (
        <Note tone="warn" role="alert">
          {t("data.proposals.refused")}
          <ul style={{ margin: 0, paddingInlineStart: 20 }}>
            {refused.map((r) => (
              <li key={r.proposal.id}>
                {asks(r)}{" "}
                {t([`data.errors.${r.code}`, `realEstate.form.errors.${r.code}`], {
                  defaultValue: t("data.errors.question_closed"),
                })}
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
                    checked={chosen.some((p) => p.id === proposal.id)}
                    disabled={
                      decide.approving.length > 0 ||
                      isTaken(proposal) ||
                      (asksIfSame(proposal) && !others.has(proposal.seen))
                    }
                    onChange={(e) => {
                      setTicked(toggled(proposal.seen, e.currentTarget.checked));
                    }}
                  />
                  <Stack gap={6} style={{ flex: "1 1 240px", minWidth: 0 }}>
                    <Box id={labelId}>
                      <Text component="div" fz={15} lh={1.45}>
                        {asks(w)}
                      </Text>
                    </Box>
                    {proposal.file?.pair && <RowPair of={proposal.file.pair} />}
                    <What proposal={proposal} lookups={lookups} answerId={`${labelId}-answer`} />
                    {asksIfSame(proposal) && (
                      <Note tone="warn">
                        {alikeOf(proposal).map(({ id, key, name, number }) => (
                          <div key={id}>{t(`data.proposals.${key}`, { name, number })}</div>
                        ))}
                        {!isTaken(proposal) && (
                          <Checkbox
                            mt={8}
                            label={t(
                              proposal.new_account
                                ? "data.proposals.account.another"
                                : "data.proposals.home.another",
                            )}
                            checked={others.has(proposal.seen)}
                            disabled={decide.approving.length > 0}
                            onChange={(e) => {
                              setOthers(toggled(proposal.seen, e.currentTarget.checked));
                            }}
                          />
                        )}
                      </Note>
                    )}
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

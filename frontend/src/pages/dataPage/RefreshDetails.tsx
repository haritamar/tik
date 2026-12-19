import { Box, Stack, Text, UnstyledButton } from "@mantine/core";
import { useState } from "react";
import { Trans, useTranslation } from "react-i18next";

import { useSecurityName } from "../../analytics/securityNames";
import { NameList } from "../../analytics/ValueNotice";
import { useLanguage } from "../../i18n/LanguageProvider";
import { formatNumber } from "../../lib/format";
import { token } from "../../theme/theme";
import { type NoteData, NoteText, SecurityLink } from "./Notice";
import { Reason } from "./RefreshReason";
import { type ProblemCard, reasonOf, type RefreshResult, summarize } from "./refreshResults";
import { Note } from "./ui";

// What a market data refresh did, in the portfolio's words: a one-line summary, the problems first,
// then only the securities that got something new. The server's English lines stay in the
// CLI; here every message is a code with wording in he.json and en.json.

function useProviderName() {
  const { t } = useTranslation();
  return (code: string) =>
    t(`data.refresh.providers.${code}`, { defaultValue: t("data.refresh.providers.other") });
}

/** A result as a note, with its source named in words (the wording never shows a ticker). */
function useNoteOf() {
  const providerName = useProviderName();
  return (r: RefreshResult): NoteData => ({
    code: r.code,
    params:
      typeof r.params.provider === "string"
        ? { ...r.params, provider: providerName(r.params.provider) }
        : r.params,
    text: r.text,
  });
}

/** A warning or failure with its reason (and what to do) where it has one. */
function Problem({ result }: { result: RefreshResult }) {
  const noteOf = useNoteOf();
  const nameOf = useSecurityName();
  const reason = reasonOf(result);
  return (
    <Note tone={result.level === "failure" ? "loss" : "warn"} role="alert">
      <Stack gap={4}>
        <Text fz={14}>
          {result.security_id !== null && (
            <>
              <SecurityLink id={result.security_id}>
                {nameOf(result.security_id, result.security_name ?? "")}
              </SecurityLink>
              {": "}
            </>
          )}
          <NoteText note={noteOf(result)} />
        </Text>
        {reason !== null && <Reason reason={reason} />}
      </Stack>
    </Note>
  );
}

/** One card for what one source failed to fetch for the same reason: securities, funds (their
 * names link to their details) or currencies. A long list is cut (a toggle shows all). */
function GroupedProblem({ card }: { card: ProblemCard }) {
  const { t } = useTranslation();
  const providerName = useProviderName();
  const [open, setOpen] = useState(false);
  const nameOf = useSecurityName();
  const listed = card.items ?? [];
  const items = listed.map((s) => {
    const name = nameOf(s.id, s.name);
    return {
      key: `${String(s.id)}-${s.name}`,
      name,
      node: s.id === null ? undefined : <SecurityLink id={s.id}>{name}</SecurityLink>,
    };
  });
  return (
    <Note tone={card.result.level === "failure" ? "loss" : "warn"} role="alert">
      <Stack gap={4}>
        <Text fz={14}>
          <Trans
            t={t}
            i18nKey={`data.refresh.problem.${card.result.code}`}
            count={listed.length}
            values={{ provider: providerName(card.provider) }}
            components={{ names: <NameList items={items} collapsed={!open} /> }}
          />
        </Text>
        <Reason
          reason={reasonOf(card.result) ?? "other"}
          funds={card.result.code === "prices_failed" && card.provider === "funder"}
          retry={card.result.code !== "ter_failed" && card.result.code !== "mix_failed"}
        />
        {listed.length > 3 && (
          <UnstyledButton
            fz={14}
            fw={600}
            c={token("link")}
            aria-expanded={open}
            onClick={() => {
              setOpen((o) => !o);
            }}
            style={{ textAlign: "start" }}
          >
            {open ? t("analytics.showFewer") : t("analytics.showAll")}
          </UnstyledButton>
        )}
      </Stack>
    </Note>
  );
}

const cell = { padding: "6px 8px", textAlign: "start", verticalAlign: "top" } as const;

export function RefreshDetails({ results }: { results: readonly RefreshResult[] }) {
  const { t } = useTranslation();
  const { language } = useLanguage();
  const providerName = useProviderName();
  const noteOf = useNoteOf();
  const nameOf = useSecurityName();
  const found = summarize(results);
  if (results.length === 0) return null;

  const parts: string[] = [];
  parts.push(
    found.changed.some((s) => s.added.length > 0)
      ? t("data.refresh.summary.prices", {
          count: found.changed.filter((s) => s.added.length > 0).length,
        })
      : t("data.refresh.summary.noPrices"),
  );
  if (found.unchanged.length > 0)
    parts.push(t("data.refresh.summary.unchanged", { count: found.unchanged.length }));
  if (found.cpi)
    parts.push(
      found.cpi.months === 0
        ? t("data.refresh.summary.cpiCurrent")
        : found.cpi.upTo === null
          ? t("data.refresh.summary.cpiEarlier")
          : t("data.refresh.summary.cpiNew", { upTo: found.cpi.upTo }),
    );
  if (found.fx)
    parts.push(
      found.fx.days > 0
        ? t("data.refresh.summary.fxNew", { count: found.fx.days })
        : t("data.refresh.summary.fxCurrent"),
    );

  const hasDetails = found.changed.length > 0 || found.general.length > 0;
  return (
    <Stack gap={10}>
      {found.cards.map((card) =>
        card.items ? (
          <GroupedProblem key={card.key} card={card} />
        ) : (
          <Problem key={card.key} result={card.result} />
        ),
      )}
      <Text fz={14} role="status">
        {parts.join(" · ")}
      </Text>
      {hasDetails && (
        <details>
          <summary style={{ cursor: "pointer", fontSize: 14, minHeight: 44, lineHeight: "44px" }}>
            {t("data.refresh.details")}
          </summary>
          <Stack gap={8}>
            {found.changed.length > 0 && (
              <table style={{ borderCollapse: "collapse", fontSize: 13, width: "100%" }}>
                <thead>
                  <tr style={{ color: token("muted") }}>
                    <th scope="col" style={cell}>
                      {t("data.refresh.columns.security")}
                    </th>
                    <th scope="col" style={cell}>
                      {t("data.refresh.columns.count")}
                    </th>
                    <th scope="col" style={cell}>
                      {t("data.refresh.columns.source")}
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {found.changed.map((s) => (
                    <tr key={s.id} style={{ borderTop: `1px solid ${token("line")}` }}>
                      <td style={cell}>
                        <SecurityLink id={s.id}>{nameOf(s.id, s.name)}</SecurityLink>
                        {s.notes.map((n) => (
                          <Text key={n.code + n.text} fz={12} c={token("muted")}>
                            <NoteText note={noteOf(n)} />
                          </Text>
                        ))}
                      </td>
                      <td style={cell}>
                        {s.added.map((a) => (
                          <div key={a.provider}>
                            <bdi>{formatNumber(String(a.count), language)}</bdi>
                          </div>
                        ))}
                      </td>
                      <td style={cell}>
                        {s.added.map((a) => (
                          <div key={a.provider}>
                            <bdi>{providerName(a.provider)}</bdi>
                          </div>
                        ))}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            {found.general.map((r) => (
              <Text key={r.code + r.text} fz={13} c={token("muted")}>
                <NoteText note={noteOf(r)} />
              </Text>
            ))}
          </Stack>
        </details>
      )}
      {found.unchanged.length > 0 && (
        <details>
          <summary style={{ cursor: "pointer", fontSize: 14, minHeight: 44, lineHeight: "44px" }}>
            {t("data.refresh.unchangedList", { count: found.unchanged.length })}
          </summary>
          <Box component="ul" m={0} pl={20} fz={13} c={token("muted")}>
            {found.unchanged.map((s) => (
              <li key={s.id}>
                <SecurityLink id={s.id}>{nameOf(s.id, s.name)}</SecurityLink>
              </li>
            ))}
          </Box>
        </details>
      )}
    </Stack>
  );
}

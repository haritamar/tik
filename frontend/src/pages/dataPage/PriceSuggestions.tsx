import { Anchor, Box, Stack, Text, Title } from "@mantine/core";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { useSecurityName } from "../../analytics/securityNames";
import { formatDate } from "../../lib/format";
import { token } from "../../theme/theme";
import { type PriceGap, type StagedFile, usePortfolioScope, usePriceGaps } from "./dataApi";
import { type FailureDetails, FileFailure } from "./FileFailure";
import {
  failureDetail,
  priceFilesOf,
  type PriceUpload,
  PriceUploadButton,
  PriceUploadCard,
  siteWords,
} from "./PriceFile";
import { Note } from "./ui";

// Better prices: a fund or a bond tik priced between two known prices on days it was held (its old
// prices; Funder keeps about a year, or five of a bond, and Yahoo a bond's last day) can be made exact with its price
// history from Maya, or for a bond from TASE's site, which the person downloads by hand (tik can't
// fetch it). So can one with no price at all on those days, which cuts
// its account's history: the file brings that back (#39). The same upload as the reports takes the file. Not a
// question tik waits on, so it isn't in Data's open count.

/** MM/YYYY of an ISO date. */
export function monthYear(iso: string): string {
  const [year, month] = iso.split("-");
  return `${month ?? ""}/${year ?? ""}`;
}

interface Failure {
  file: string;
  code: string;
  detail?: string | undefined;
  details?: FailureDetails | undefined;
}

/** What an upload from one suggestion brought back. `seq` changes with each upload. */
interface Group {
  id: number;
  /** The security's name, for the group's label (its suggestion may be gone by then). */
  name: string;
  seq: number;
  files: PriceUpload[];
  failures: Failure[];
}

function Suggestion({
  gap,
  onResults,
}: {
  gap: PriceGap;
  onResults: (results: StagedFile[]) => void;
}) {
  const { t } = useTranslation();
  const name = useSecurityName()(gap.security_id, gap.name);
  const words = siteWords(gap.site);
  return (
    <Box
      component="article"
      aria-label={name}
      style={{
        minWidth: 0,
        background: token("card"),
        borderRadius: 20,
        padding: "18px 20px",
        border: `1px solid ${token("line")}`,
      }}
    >
      <Stack gap={10}>
        <Text fz={15} lh={1.5}>
          {t(`${words}.${gap.missing > 0 ? "missing" : "suggestion"}`, {
            name,
            number: gap.tase_number,
            count: gap.missing > 0 ? gap.missing : gap.days,
            from: monthYear(gap.missing_first ?? gap.first),
            to: monthYear(gap.missing_last ?? gap.last),
          })}
        </Text>
        {gap.cuts.map((cut) => (
          <Text key={cut.account_id} fz={15} lh={1.5}>
            {t(cut.restores_from ? "data.prices.restores" : "data.prices.cuts", {
              account: cut.account,
              from: formatDate(cut.history_from),
              restored: cut.restores_from ? formatDate(cut.restores_from) : "",
            })}
          </Text>
        ))}
        {gap.money_market && gap.missing === 0 && (
          <Text fz={14} lh={1.5}>
            {t("data.prices.moneyMarket")}
          </Text>
        )}
        <Text fz={14} c={token("muted")} lh={1.5}>
          {t(`${words}.how`)}
        </Text>
        <Text fz={14} fw={600} lh={1.5}>
          {t(`${words}.chooseDates`, {
            from: formatDate(gap.range_start),
            to: formatDate(gap.range_end),
          })}
        </Text>
        <Box style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "10px 16px" }}>
          <Anchor
            href={gap.url}
            target="_blank"
            rel="noopener noreferrer"
            fz={15}
            c={token("accent-text")}
          >
            {t(`${words}.open`, { number: gap.tase_number })}
          </Anchor>
          <PriceUploadButton label={t("data.prices.upload", { name })} onResults={onResults} />
        </Box>
      </Stack>
    </Box>
  );
}

/**
 * The preview (and the failures) of an upload, right under the suggestion that started it. It
 * takes the focus and scrolls into view when new results arrive, so they aren't missed below.
 */
function Results({
  group,
  gap,
  name,
  onClose,
}: {
  group: Group;
  gap: PriceGap | undefined;
  name: string;
  onClose: (key: string) => void;
}) {
  const { t } = useTranslation();
  const box = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = box.current;
    if (!el) return;
    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    // jsdom has no scrollIntoView.
    if (typeof el.scrollIntoView === "function") {
      el.scrollIntoView({ behavior: reduced ? "auto" : "smooth", block: "nearest" });
    }
    el.focus({ preventScroll: true });
  }, [group.seq]);
  return (
    <Box
      ref={box}
      role="group"
      tabIndex={-1}
      aria-label={t("data.prices.results", { name })}
      style={{ outline: "none" }}
    >
      <Stack gap={12}>
        {group.failures.map((f) => (
          <Note key={f.file} tone="loss" role="alert">
            <bdi dir="ltr" style={{ fontWeight: 600 }}>
              {f.file}
            </bdi>
            {": "}
            <FileFailure code={f.code} detail={f.detail} details={f.details} />
          </Note>
        ))}
        {group.files.map((file) => (
          <PriceUploadCard
            key={file.key}
            file={file}
            gap={gap}
            onClose={() => {
              onClose(file.key);
            }}
          />
        ))}
      </Stack>
    </Box>
  );
}

export function PriceSuggestionsSection() {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const gaps = usePriceGaps();
  const nameOf = useSecurityName();
  const [groups, setGroups] = useState<Group[]>([]);
  const [seq, setSeq] = useState(0);

  // A failed or empty list says nothing: the suggestion is an extra, not something to alarm.
  const list = gaps.data ?? [];
  if (!canManage || (list.length === 0 && groups.length === 0)) return null;

  const onResults = (id: number, name: string, results: StagedFile[]) => {
    const failures = results.flatMap((r) =>
      r.error
        ? [
            {
              file: r.file_name,
              code: r.error.code,
              detail: failureDetail(r, t, nameOf),
              details: r.error.details,
            },
          ]
        : [],
    );
    const next = seq + 1;
    setSeq(next);
    setGroups((prev) => {
      const old = prev.find((g) => g.id === id);
      const files = [...priceFilesOf(results), ...(old?.files ?? [])];
      return [...prev.filter((g) => g.id !== id), { id, name, seq: next, files, failures }];
    });
  };
  const close = (id: number, key: string) => {
    setGroups((prev) =>
      prev
        .map((g) => (g.id === id ? { ...g, files: g.files.filter((f) => f.key !== key) } : g))
        .filter((g) => g.files.length > 0 || g.failures.length > 0),
    );
  };
  const shown = (group: Group, gap: PriceGap | undefined, name: string) => (
    <Results
      key={`results-${String(group.id)}`}
      group={group}
      gap={gap}
      name={name}
      onClose={(key) => {
        close(group.id, key);
      }}
    />
  );
  // A saved security's suggestion is gone, but its saved note stays where it was.
  const orphans = groups.filter((g) => !list.some((gap) => gap.security_id === g.id));

  return (
    <Box component="section" data-fb="price-suggestions" aria-labelledby="prices-title">
      <Stack gap={12}>
        <Title id="prices-title" order={2} fz={19} fw={600}>
          {t("data.prices.sectionTitle")}
        </Title>
        {/* One flat, keyed list, so a saved note keeps its state when its suggestion is gone. */}
        {[
          ...list.flatMap((gap) => {
            const group = groups.find((g) => g.id === gap.security_id);
            return [
              <Suggestion
                key={`gap-${String(gap.security_id)}`}
                gap={gap}
                onResults={(results) => {
                  onResults(gap.security_id, gap.name, results);
                }}
              />,
              ...(group ? [shown(group, gap, nameOf(gap.security_id, gap.name))] : []),
            ];
          }),
          ...orphans.map((g) => shown(g, undefined, nameOf(g.id, g.name))),
        ]}
      </Stack>
    </Box>
  );
}

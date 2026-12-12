import { Anchor, Box, Stack, Text, Title } from "@mantine/core";
import type { ReactNode } from "react";
import { Trans, useTranslation } from "react-i18next";

import { useNotAdmin } from "../../auth/useMe";
import { token } from "../../theme/theme";
import { type TrackFileSuggestion, usePortfolioScope, useTrackFileSuggestions } from "./dataApi";
import { NoteText } from "./Notice";
import { isolate, trackQuestionId } from "./Questions";
import { Note } from "./ui";

// Pension track files: one card for all the pension accounts that miss track data, with what each
// one misses and only the steps still needed. One download covers every fund, so a step shows
// once however many accounts need it. The files are optional extras and the links are for the
// user to open: nothing is fetched. Not an open question: nothing waits on it, so it isn't in
// Data's count.

type Step = TrackFileSuggestion["steps"][number];

const ORDER: readonly Step[] = ["tracks_csv", "answer", "answer_again", "mix"];
// The site's own option names stay in Hebrew in both languages.
// In the order of the clicks: level and assets show only once the XML icon is pressed.
const MIX_OPTIONS = ["funds", "month", "open", "level", "assets", "download"] as const;

function Muted({ children }: { children: ReactNode }) {
  return (
    <Text fz={14} c={token("muted")} lh={1.5}>
      {children}
    </Text>
  );
}

function SiteLink({ href, children }: { href: string; children: ReactNode }) {
  return (
    <Anchor
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      fz={15}
      c={token("accent-text")}
      style={{ alignSelf: "flex-start" }}
    >
      {children}
    </Anchor>
  );
}

/** What one account misses, and its track as far as it is known. */
function AccountLine({ s }: { s: TrackFileSuggestion }) {
  const { t } = useTranslation();
  let track: string | null = null;
  if (s.track_id !== null)
    track = s.track_name
      ? t("data.trackFiles.track", { track: isolate(s.track_name), number: s.track_id })
      : t("data.trackFiles.trackNumber", { number: s.track_id });
  else if (s.report_track)
    track = t("data.trackFiles.reportTrack", { track: isolate(s.report_track) });
  return (
    <li>
      <Text fz={15} lh={1.5}>
        <NoteText note={s.note} />
      </Text>
      {track && <Muted>{track}</Muted>}
    </li>
  );
}

function StepBody({ step, list }: { step: Step; list: TrackFileSuggestion[] }) {
  const { t } = useTranslation();
  const first = list[0];
  const addHere = t("data.trackFiles.addHere", { section: t("data.add.title") });
  switch (step) {
    case "tracks_csv":
      return (
        <>
          <Muted>
            {t("data.trackFiles.step.tracks_csv.text")} {t("data.trackFiles.allFunds")} {addHere}
          </Muted>
          <SiteLink href={first?.tracks_url ?? ""}>
            {t("data.trackFiles.step.tracks_csv.open")}
          </SiteLink>
        </>
      );
    case "answer": {
      // With its list of tracks stored, the account's question is already open above.
      const open = list.find((s) => s.steps[0] === "answer");
      const id = open && trackQuestionId(open.account_id);
      const waits = list.some((s) => s.steps.includes("tracks_csv") && s.steps.includes("answer"));
      return (
        <>
          <Muted>
            {t(waits ? "data.trackFiles.step.answer.text" : "data.trackFiles.step.answer.textOpen")}
          </Muted>
          {id && (
            <Anchor
              href={`#${id}`}
              onClick={(e) => {
                e.preventDefault();
                const card = document.getElementById(id);
                card?.scrollIntoView({ behavior: "smooth", block: "center" });
                card?.focus();
              }}
              fz={15}
              c={token("accent-text")}
              style={{ alignSelf: "flex-start" }}
            >
              {t("data.freshness.toQuestion")}
            </Anchor>
          )}
        </>
      );
    }
    case "answer_again":
      return (
        <Muted>
          {t("data.trackFiles.step.answer_again.text", {
            none: t("data.track.none"),
            change: t("data.questions.changeAnswer"),
          })}
        </Muted>
      );
    case "mix":
      return (
        <>
          <Muted>{t("data.trackFiles.step.mix.text")}</Muted>
          <Box
            component="ol"
            style={{
              margin: 0,
              paddingInlineStart: 20,
              listStyleType: "decimal",
              fontSize: 14,
              lineHeight: 1.6,
            }}
          >
            {MIX_OPTIONS.map((option) => (
              <li key={option}>
                <Trans
                  t={t}
                  i18nKey={`data.trackFiles.option.${option}`}
                  components={{ site: <bdi lang="he" style={{ fontWeight: 600 }} /> }}
                />
              </li>
            ))}
          </Box>
          <Muted>
            {t("data.trackFiles.allFunds")} {addHere}
          </Muted>
          <SiteLink href={first?.pensia_url ?? ""}>{t("data.trackFiles.step.mix.open")}</SiteLink>
        </>
      );
  }
}

export function TrackFilesSection() {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const notAdmin = useNotAdmin(); // shared data: only the operator's admin saves it
  const suggestions = useTrackFileSuggestions();
  // A failed or empty list says nothing: this is an extra, not something to alarm.
  const list = suggestions.data ?? [];
  if (!canManage || list.length === 0) return null;
  const steps = ORDER.filter((step) => list.some((s) => s.steps.includes(step)));
  return (
    <Box component="section" data-fb="track-files" aria-labelledby="track-files-title">
      <Stack gap={12}>
        <Title id="track-files-title" order={2} fz={19} fw={600}>
          {t("data.trackFiles.sectionTitle")}
        </Title>
        <Box
          component="article"
          aria-label={t("data.trackFiles.sectionTitle")}
          style={{
            minWidth: 0,
            background: token("card"),
            borderRadius: 20,
            padding: "18px 20px",
            border: `1px solid ${token("line")}`,
          }}
        >
          <Stack gap={14}>
            <Muted>{t("data.trackFiles.why")}</Muted>
            <Stack component="ul" gap={8} style={{ listStyle: "none", margin: 0, padding: 0 }}>
              {list.map((s) => (
                <AccountLine key={s.account_id} s={s} />
              ))}
            </Stack>
            <Title order={3} fz={15} fw={600}>
              {t("data.trackFiles.stepsTitle")}
            </Title>
            <Stack component="ol" gap={14} style={{ margin: 0, paddingInlineStart: 22 }}>
              {steps.map((step) => (
                <li key={step}>
                  <Stack gap={4}>
                    <Text fz={15} fw={600}>
                      {t(`data.trackFiles.step.${step}.title`)}
                    </Text>
                    <StepBody step={step} list={list} />
                  </Stack>
                </li>
              ))}
            </Stack>
            {steps.includes("tracks_csv") && steps.includes("mix") && (
              <Muted>{t("data.trackFiles.anyOrder")}</Muted>
            )}
            {notAdmin && steps.some((s) => s === "tracks_csv" || s === "mix") && (
              <Note tone="soft">{t("data.trackFiles.adminOnly")}</Note>
            )}
          </Stack>
        </Box>
      </Stack>
    </Box>
  );
}

import { Box, Stack, Text } from "@mantine/core";
import { Fragment } from "react";
import { useTranslation } from "react-i18next";

import { formatDate } from "../../lib/format";
import { token } from "../../theme/theme";
import { AlikeQuestion, Movement } from "./AddedBatch";
import { Pill } from "./addedParts";
import { type FileRow, type Import, useAnswerAdded } from "./dataApi";
import { FileSuggestion } from "./Proposals";
import { isolate } from "./Questions";
import { ActionButton, cardPartId, ErrorNote, jumpTarget, Note } from "./ui";

// The rows of a manual file that look like ones an assistant's saved batch added
// (docs/plan/06-import-pipeline.md): the file doesn't replace those, so of each it is asked whether
// it is the same movement. The file's other rows aren't listed.

export function FileRows({
  imp,
  rows,
  canManage,
}: {
  imp: Import;
  rows: FileRow[];
  canManage: boolean;
}) {
  const { t } = useTranslation();
  const answer = useAnswerAdded(imp.id);
  const send = (number: number, said: "reset" | "same" | "different", other?: string) => {
    answer.mutate({
      answers: [{ rows: [number], answer: said, ...(other === undefined ? {} : { other }) }],
    });
  };
  return (
    <Stack gap={10}>
      <Box
        component="ul"
        aria-label={t("data.added.rowsTitle")}
        m={0}
        p={0}
        style={{ display: "flex", flexDirection: "column", gap: 8 }}
      >
        {rows.map(({ number, row, alike, different, same_as: same, same_gone: gone }) => {
          const target = jumpTarget(cardPartId(imp.id, `row-${String(number)}`));
          return (
            <li
              key={number}
              {...target}
              aria-label={t("data.added.row", { number })}
              style={{
                background: token("soft"),
                borderRadius: 12,
                padding: "10px 12px",
                listStyle: "none",
                display: "flex",
                flexDirection: "column",
                gap: 8,
                ...target.style,
              }}
            >
              <Box
                style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "4px 10px" }}
              >
                <Text fw={700} fz={15}>
                  {t("data.added.row", { number })}
                </Text>
                {(same !== null || gone) && <Pill tone="warn">{t("data.added.rowLeftOut")}</Pill>}
              </Box>
              {alike.length === 0 && (
                <Text fz={14}>
                  <Movement of={row} />
                </Text>
              )}
              {same !== null && (
                <Stack gap={4}>
                  <Text fz={14}>{t("data.added.sameAs", { source: isolate(same.source) })}</Text>
                  <Text fz={13} c={token("muted")}>
                    <Movement of={same} />
                  </Text>
                </Stack>
              )}
              {gone && <Note tone="warn">{t("data.added.sameGone")}</Note>}
              {different.map((d) => (
                <Text key={d.key} fz={13} c={token("muted")}>
                  {t("data.added.saidDifferent", {
                    source: isolate(d.source),
                    day: formatDate(d.day),
                  })}
                </Text>
              ))}
              {alike.map((a) => (
                <Fragment key={a.key}>
                  <AlikeQuestion
                    number={number}
                    mine={<Movement of={row} />}
                    other={a}
                    canManage={canManage}
                    answering={answer.isPending}
                    onAnswer={(said) => {
                      send(number, said, a.key);
                    }}
                  />
                  <FileSuggestion
                    importId={imp.id}
                    asks="row_same"
                    pair={{ number, other: a.key }}
                  />
                </Fragment>
              ))}
              {canManage && (same !== null || gone || different.length > 0) && (
                <Box>
                  <ActionButton
                    disabled={answer.isPending}
                    {...(gone ? { "aria-label": t("data.added.keepRowLabel", { number }) } : {})}
                    onClick={() => {
                      send(number, "reset");
                    }}
                  >
                    {t(gone ? "data.added.keepRow" : "data.added.changeAnswer")}
                  </ActionButton>
                </Box>
              )}
            </li>
          );
        })}
      </Box>
      <ErrorNote error={answer.error} />
    </Stack>
  );
}

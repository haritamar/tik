import { Anchor, Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { token } from "../theme/theme";
import { distinctNotes, type NoteData, NoteText } from "./dataPage/Notice";

/** Each thing missing from the figures in words, once each. */
export function ProblemList({ problems }: { problems: readonly NoteData[] }) {
  return distinctNotes(problems).map((p) => (
    <Text key={`${p.code}:${JSON.stringify(p.params)}`} fz={13} c={token("muted")}>
      <NoteText note={p} />
    </Text>
  ));
}

/** How many figures couldn't be computed, the link to Data, and each reason under it. */
export function Problems({ problems }: { problems: readonly NoteData[] }) {
  const { t } = useTranslation();
  if (problems.length === 0) return null;
  return (
    <Stack gap={6} data-fb="problems">
      <Text fz={14} c={token("warn")}>
        {t("analytics.problems", { count: distinctNotes(problems).length })}{" "}
        <Anchor href="#/data" c={token("link")} fz={14} fw={600}>
          {t("analytics.toData")}
        </Anchor>
      </Text>
      <ProblemList problems={problems} />
    </Stack>
  );
}

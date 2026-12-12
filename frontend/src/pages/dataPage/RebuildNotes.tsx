import { Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { token } from "../../theme/theme";
import { useRebuildNotes } from "./dataApi";
import { NoteText } from "./Notice";
import { Panel, SectionTitle } from "./ui";

// Before a rebuild: what would stop one (a report or price file tik no longer keeps; adding the
// same file again puts it back) and what it would change (securities with the same symbol that
// it would merge). Shown only when there is something to say; not one of Data's open questions.

export function RebuildNotesSection() {
  const { t } = useTranslation();
  const notes = useRebuildNotes();
  if (!notes.data || notes.data.length === 0) return null;
  return (
    <Panel labelledBy="rebuild-notes" fb="rebuild-notes">
      <Stack gap={12}>
        <SectionTitle
          id="rebuild-notes"
          title={t("data.rebuildNotes.title")}
          note={t("data.rebuildNotes.note")}
        />
        <ul style={{ margin: 0, paddingInlineStart: 20 }}>
          {notes.data.map((n, i) => (
            <li key={`${n.code}-${String(i)}`}>
              <Text fz={15} lh={1.55} c={n.level === "info" ? token("muted") : token("text")}>
                <NoteText note={n} />
              </Text>
            </li>
          ))}
        </ul>
      </Stack>
    </Panel>
  );
}

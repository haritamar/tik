import { Stack, Text } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { useNotAdmin } from "../../auth/useMe";
import { token } from "../../theme/theme";
import { type MissingData, useMissingData, usePortfolioScope } from "./dataApi";
import { NoteText } from "./Notice";
import { Panel, SectionTitle } from "./ui";

// What cuts an account's history short or leaves days uncounted: a security with no price at all
// while it was held, an exchange rate, a monthly statement, each with what would bring the days
// back (#39). Returns names the same causes. Not an open question: nothing waits on it, so it
// isn't in Data's count.

function FixText({ item }: { item: MissingData }) {
  const { t } = useTranslation();
  const notAdmin = useNotAdmin();
  if (!item.fix) return null;
  // Prices and rates are shared: only the administrator sets or refreshes them.
  const key =
    !notAdmin || item.fix === "statement" ? item.fix : item.fix === "rate" ? "adminRate" : "admin";
  return (
    <Text fz={14} lh={1.5} c={token("muted")}>
      {t(`data.missing.fix.${key}`)}
    </Text>
  );
}

export function MissingDataSection() {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const missing = useMissingData();
  // A failed or empty list says nothing here: the figures' own pages name what they lack.
  if (!missing.data || missing.data.length === 0) return null;
  return (
    <Panel labelledBy="missing-data" fb="missing-data">
      <Stack gap={12}>
        <SectionTitle
          id="missing-data"
          title={t("data.missing.title")}
          note={t("data.missing.note")}
        />
        <ul style={{ margin: 0, paddingInlineStart: 20, display: "grid", gap: 10 }}>
          {missing.data.map((item) => (
            <li
              key={`${String(item.account_id)}-${item.note.code}-${JSON.stringify(item.note.params)}`}
            >
              <Text fz={15} lh={1.55}>
                <NoteText note={item.note} />
              </Text>
              {canManage && <FixText item={item} />}
            </li>
          ))}
        </ul>
      </Stack>
    </Panel>
  );
}

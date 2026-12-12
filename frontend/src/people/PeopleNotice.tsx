import { Anchor, Box } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { Note } from "../pages/dataPage/ui";
import { token } from "../theme/theme";
import { usePeople } from "./peopleApi";

/** On the main screen, for an admin, while invited people wait for approval. */
export function PeopleNotice() {
  const { t } = useTranslation();
  const count = usePeople().data?.requests.length ?? 0;
  if (count === 0) return null;
  return (
    <Box mb={16} data-fb="people-notice">
      <Note tone="soft" role="status">
        <Box style={{ display: "flex", flexWrap: "wrap", gap: "4px 12px", alignItems: "center" }}>
          <span>{t("people.waiting", { count })}</span>
          <Anchor href="#/settings" fz={14} fw={600} c={token("link")}>
            {t("people.open")}
          </Anchor>
        </Box>
      </Note>
    </Box>
  );
}

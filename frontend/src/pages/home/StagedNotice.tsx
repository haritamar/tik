import { Anchor, Box } from "@mantine/core";
import { useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { type Import, usePendingImports, usePortfolioScope } from "../dataPage/dataApi";
import { Note, revealStaged } from "../dataPage/ui";

const NONE: Import[] = [];

/**
 * The portfolio's staged reports nobody approved yet, fetched or uploaded: Home's numbers don't
 * include them. One already approved and waiting its turn to be saved (`in_run`) isn't one.
 */
export function useWaitingReports(): Import[] {
  const imports = usePendingImports().data?.imports;
  return imports?.filter((imp) => imp.status === "staged" && !imp.in_run) ?? NONE;
}

/** Above Home's numbers, while reports wait for approval: they are from before those reports. */
export function StagedNotice() {
  const { t } = useTranslation();
  const client = useQueryClient();
  const { canManage } = usePortfolioScope();
  const count = useWaitingReports().length;
  if (count === 0) return null;
  return (
    <Box data-fb="staged-notice">
      <Note tone="warn" role="status">
        <Box style={{ display: "flex", flexWrap: "wrap", gap: "4px 12px", alignItems: "center" }}>
          <span>
            {/* A viewer can't approve, and Data doesn't list the files for one. */}
            {canManage ? t("home.staged.waiting", { count }) : t("home.staged.viewer", { count })}
          </span>
          {canManage && (
            <Anchor
              href="#/data"
              fz={14}
              fw={600}
              c="inherit"
              underline="always"
              onClick={(e) => {
                // Opened in another tab, the link is the Data page.
                if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
                revealStaged(() => client.isFetching() === 0);
              }}
            >
              {t("home.staged.open")}
            </Anchor>
          )}
        </Box>
      </Note>
    </Box>
  );
}

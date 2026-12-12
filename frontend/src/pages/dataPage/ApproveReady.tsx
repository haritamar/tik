import { Progress, Stack, Text } from "@mantine/core";
import { useEffect, useRef } from "react";
import { useTranslation } from "react-i18next";

import { token } from "../../theme/theme";
import { CutList } from "./CutList";
import { type ApproveRun, type Import } from "./dataApi";
import { ActionButton, Note } from "./ui";

// One button for every staged file that has nothing left to ask (`preview.ready`), its progress,
// and what came of it. A file that asks, is blocked or would replace saved data isn't included.

/** The button, or how far the saving is. `waiting` is how many files it leaves alone. */
export function ApproveReady({
  ready,
  waiting,
  run,
  running,
  disabled,
  onApprove,
}: {
  ready: Import[];
  waiting: number;
  run: ApproveRun | null;
  running: boolean;
  disabled: boolean;
  onApprove: () => void;
}) {
  const { t } = useTranslation();
  if (running) {
    const { count } = run ?? { count: 0 };
    const done = run ? run.saved + run.not_saved.length : 0;
    const n = Math.min(done + 1, count);
    const label = run ? t("data.add.approving", { n, count }) : t("data.add.approvingStart");
    return (
      <Stack gap={8} role="status">
        <Text fz={15} fw={600}>
          {label}
        </Text>
        <Progress.Root size="lg" radius="xl">
          <Progress.Section value={count > 0 ? (100 * done) / count : 0} aria-label={label} />
        </Progress.Root>
        <Text fz={14} c={token("muted")}>
          {t("data.add.approvingNote")}
        </Text>
      </Stack>
    );
  }
  if (ready.length < 2) return null;
  return (
    <Stack gap={8} align="flex-start">
      <ActionButton
        primary
        disabled={disabled}
        onClick={onApprove}
        aria-describedby="approve-ready-note"
      >
        {t("data.add.approveReady", { count: ready.length })}
      </ActionButton>
      <Text id="approve-ready-note" fz={14} c={token("muted")}>
        {t("data.add.approveNote")}
        {waiting > 0 && ` ${t("data.add.approveOthers", { count: waiting })}`}
      </Text>
    </Stack>
  );
}

/** How the last approval ended: how many were saved, and each file that wasn't, with why. */
export function ApproveResult({
  run,
  running,
  waiting,
}: {
  run: ApproveRun | null;
  running: boolean;
  /** The files still staged: one settled since (saved on its own, discarded) is no longer named. */
  waiting: ReadonlySet<number>;
}) {
  const { t } = useTranslation();
  const box = useRef<HTMLDivElement>(null);
  const was = useRef(running);
  useEffect(() => {
    // The button that had the focus is gone: take it to the result, unless it is elsewhere now.
    if (was.current && !running && document.activeElement === document.body) box.current?.focus();
    was.current = running;
  }, [running]);
  if (run === null || running) return null;
  const failed = run.not_saved.filter((f) => waiting.has(f.id));
  if (run.saved === 0 && failed.length === 0) return null;
  return (
    <Stack gap={10} ref={box} tabIndex={-1}>
      {run.saved > 0 && (
        <Note tone="gain" role="status">
          <span aria-hidden="true">✓ </span>
          {t("data.add.approved", { count: run.saved })}
        </Note>
      )}
      {failed.length > 0 && (
        <Note tone="warn" role="alert">
          <Stack gap={6}>
            <span>{t("data.add.notApproved", { count: failed.length })}</span>
            <CutList>
              {failed.map((f) => (
                <div key={f.id}>
                  <bdi dir="ltr" style={{ fontWeight: 600, overflowWrap: "anywhere" }}>
                    {f.file_name}
                  </bdi>
                  {": "}
                  {t(`data.errors.${f.code}`, { defaultValue: t("data.errors.unknown") })}
                </div>
              ))}
            </CutList>
          </Stack>
        </Note>
      )}
    </Stack>
  );
}

import { Box, Group, Stack, Text } from "@mantine/core";
import { lazy, type ReactNode, Suspense } from "react";
import { Trans, useTranslation } from "react-i18next";

import { token } from "../../theme/theme";
import { ActionButton } from "../dataPage/ui";
import { ChangeError } from "./PropertyForm";
import { type Property, useAnswerAddress, useCheckAddress, useSaveProperty } from "./realEstateApi";

const PropertyMap = lazy(() => import("./PropertyMap"));

/** Where the property is: a small map (as wide as the card on a phone), or in its place what is
 * missing for one. The address is looked up after saving; a match that reads differently is asked
 * about first. Without a match, a street missing from the official list is said, with those that may
 * have been meant. */
export function Location({
  property,
  canManage,
  onEdit,
}: {
  property: Property;
  canManage: boolean;
  onEdit: () => void;
}) {
  const { t } = useTranslation();
  const check = useCheckAddress(property.account_id);
  const answer = useAnswerAddress(property.account_id);
  const save = useSaveProperty();
  const { check: state, matched, latitude, longitude } = property.location;

  if (state === "confirmed" && latitude !== null && longitude !== null)
    return (
      <Stack gap={4} style={PLACE}>
        <Box h={200}>
          <Suspense fallback={null}>
            <PropertyMap
              latitude={latitude}
              longitude={longitude}
              label={t("realEstate.location.map", { name: property.name })}
              zoomIn={t("realEstate.location.zoomIn")}
              zoomOut={t("realEstate.location.zoomOut")}
              credit={t("realEstate.location.credit")}
            />
          </Suspense>
        </Box>
        <Text fz={13} c={token("muted")}>
          <Trans
            t={t}
            i18nKey="realEstate.location.found"
            components={{ address: <bdi dir="auto">{matched}</bdi> }}
          />
        </Text>
      </Stack>
    );

  const similar = property.location.similar_streets;
  const complete = Boolean(property.street && property.city);
  const look = (label: string) => (
    <ActionButton
      loading={check.isPending}
      onClick={() => {
        check.mutate(null);
      }}
    >
      {label}
    </ActionButton>
  );
  let text: ReactNode;
  let action: ReactNode = null;
  if (!complete) {
    text = t("realEstate.location.incomplete");
    action = <ActionButton onClick={onEdit}>{t("realEstate.location.addAddress")}</ActionButton>;
  } else if (state === "waiting") {
    text = t("realEstate.location.waiting");
  } else if (state === "suggested" && matched !== null && canManage) {
    text = (
      <Trans
        t={t}
        i18nKey="realEstate.location.suggested"
        components={{ address: <bdi dir="auto">{matched}</bdi> }}
      />
    );
    action = ([true, false] as const).map((correct) => (
      <ActionButton
        key={String(correct)}
        primary={correct}
        loading={answer.isPending && answer.variables.correct === correct}
        disabled={answer.isPending}
        onClick={() => {
          answer.mutate({ matched, correct });
        }}
      >
        {t(correct ? "realEstate.location.yes" : "realEstate.location.no")}
      </ActionButton>
    ));
  } else if (state === "not_found") {
    text = t("realEstate.location.not_found");
    action = <ActionButton onClick={onEdit}>{t("realEstate.location.fix")}</ActionButton>;
  } else if (state === "failed") {
    text = t("realEstate.location.failed");
    action = look(t("realEstate.location.retry"));
  } else {
    text = t("realEstate.location.unchecked");
    action = look(t("realEstate.location.check"));
  }
  return (
    <Stack
      gap={8}
      data-fb="property-location"
      style={{ ...PLACE, background: token("soft"), borderRadius: 12, padding: "12px 14px" }}
    >
      <Text fz={14} aria-live="polite">
        {text}
      </Text>
      {canManage && action && <Group gap={8}>{action}</Group>}
      {property.location.street_unlisted && (
        <>
          <Text fz={14}>{t("realEstate.location.unlisted")}</Text>
          {canManage && similar.length > 0 && (
            <Group gap={8} role="group" aria-label={t("realEstate.location.similar")}>
              <Text fz={14}>{t("realEstate.location.similar")}</Text>
              {similar.map((street) => (
                <ActionButton
                  key={street}
                  loading={save.isPending && save.variables.body.street === street}
                  disabled={save.isPending}
                  onClick={() => {
                    save.mutate({ id: property.account_id, body: { street } });
                  }}
                >
                  <bdi dir="auto">{street}</bdi>
                </ActionButton>
              ))}
            </Group>
          )}
        </>
      )}
      <ChangeError error={check.error ?? answer.error ?? save.error} />
    </Stack>
  );
}

const PLACE = { flex: "1 1 260px", minWidth: 0 } as const;

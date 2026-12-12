import { Group, Stack, Text, TextInput } from "@mantine/core";
import type { TFunction } from "i18next";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { token } from "../../theme/theme";
import { CardSkeleton, CardTitle, ErrorState } from "../common";
import { usePortfolioScope } from "../dataPage/dataApi";
import { ActionButton, errorCode, Note } from "../dataPage/ui";
import { type Tag, useTagEdits, useTags } from "./tagsApi";

// The drawer's tags: the portfolio's own labels on this security. A manager adds an existing tag
// or creates one by typing its name, and removes one; a viewer only reads.

const TAG_MAX = 50;

/** The wording of a tag error, falling back to the general ones. */
export function tagError(error: unknown, t: TFunction): string {
  const code = errorCode(error);
  return t(`tags.errors.${code}`, {
    defaultValue: t(`data.errors.${code}`, { defaultValue: t("data.errors.unknown") }),
  });
}

function Chip({ name, onRemove }: { name: string; onRemove?: (() => void) | undefined }) {
  const { t } = useTranslation();
  return (
    <span
      style={{
        display: "inline-flex",
        alignItems: "center",
        gap: 6,
        padding: "4px 10px",
        borderRadius: 999,
        background: token("soft"),
        color: token("text"),
        fontSize: 14,
        minHeight: 32,
      }}
    >
      <bdi>{name}</bdi>
      {onRemove && (
        <button
          type="button"
          onClick={onRemove}
          aria-label={t("tags.remove", { name })}
          style={{
            border: "none",
            background: "transparent",
            color: token("muted"),
            cursor: "pointer",
            fontSize: 16,
            lineHeight: 1,
            minWidth: 24,
            minHeight: 24,
          }}
        >
          ×
        </button>
      )}
    </span>
  );
}

function AddTag({ securityId, tags }: { securityId: number; tags: readonly Tag[] }) {
  const { t } = useTranslation();
  const { create, setOn } = useTagEdits();
  const [name, setName] = useState("");
  const current = tags.filter((x) => x.security_ids.includes(securityId)).map((x) => x.id);
  const others = tags.filter((x) => !current.includes(x.id));
  const pending = create.isPending || setOn.isPending;
  const error = create.error ?? setOn.error;
  const put = (ids: number[]) => {
    setOn.mutate({ securityId, tagIds: ids });
  };
  const submit = () => {
    const text = name.trim();
    if (!text || pending) return;
    const same = tags.find((x) => x.name.toLowerCase() === text.toLowerCase());
    setName("");
    if (same) {
      if (!current.includes(same.id)) put([...current, same.id]);
      return;
    }
    create.mutate(text, {
      onSuccess: (made) => {
        put([...current, made.id]);
      },
    });
  };
  return (
    <Stack gap={8}>
      {others.length > 0 && (
        <Group gap={6} role="group" aria-label={t("tags.existing")}>
          {others.map((x) => (
            <ActionButton
              key={x.id}
              disabled={pending}
              onClick={() => {
                put([...current, x.id]);
              }}
              style={{ minHeight: 32, height: 32 }}
            >
              + {x.name}
            </ActionButton>
          ))}
        </Group>
      )}
      <form
        noValidate
        onSubmit={(e) => {
          e.preventDefault();
          submit();
        }}
      >
        <Group gap={8} align="flex-end" wrap="wrap">
          <TextInput
            label={t("tags.newLabel")}
            value={name}
            maxLength={TAG_MAX}
            onChange={(e) => {
              setName(e.currentTarget.value);
              create.reset();
              setOn.reset();
            }}
            style={{ flex: "1 1 180px" }}
          />
          <ActionButton primary type="submit" disabled={!name.trim() || pending} loading={pending}>
            {t("tags.add")}
          </ActionButton>
        </Group>
      </form>
      {error && (
        <Note tone="loss" role="alert">
          {tagError(error, t)}
        </Note>
      )}
    </Stack>
  );
}

/** A security's tags; a manager can add, create and remove them. */
export function TagsSection({ securityId }: { securityId: number }) {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const query = useTags();
  const { setOn } = useTagEdits();
  let body;
  if (query.isPending) body = <CardSkeleton lines={1} />;
  else if (query.isError) body = <ErrorState retry={() => void query.refetch()} />;
  else {
    const mine = query.data.filter((x) => x.security_ids.includes(securityId));
    body = (
      <Stack gap={10}>
        {mine.length === 0 ? (
          <Text fz={14} c={token("muted")}>
            {t("tags.none")}
          </Text>
        ) : (
          <Group gap={6} role="list" aria-label={t("tags.title")}>
            {mine.map((x) => (
              <div key={x.id} role="listitem">
                <Chip
                  name={x.name}
                  onRemove={
                    canManage
                      ? () => {
                          setOn.mutate({
                            securityId,
                            tagIds: mine.filter((m) => m.id !== x.id).map((m) => m.id),
                          });
                        }
                      : undefined
                  }
                />
              </div>
            ))}
          </Group>
        )}
        {setOn.error && canManage && (
          <Note tone="loss" role="alert">
            {tagError(setOn.error, t)}
          </Note>
        )}
        {canManage && <AddTag securityId={securityId} tags={query.data} />}
        <Text fz={13} c={token("muted")}>
          {t("tags.note")}
        </Text>
      </Stack>
    );
  }
  return (
    <Stack gap={10} data-fb="tags-section">
      <CardTitle>{t("tags.title")}</CardTitle>
      {body}
    </Stack>
  );
}

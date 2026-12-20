import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useMemo } from "react";

import { api, unwrap, unwrapEmpty } from "../../api/client";
import { forPortfolio, portfolioKey, PORTFOLIOS_KEY } from "../../api/keys";
import type { components } from "../../api/schema";
import { useMe } from "../../auth/useMe";
import { PEOPLE_KEY } from "../../people/peopleApi";
import { useRereadOnNotification } from "../../push/opened";
import { useJobRunner, usePortfolioScope } from "../dataPage/dataApi";

export type AccountPatch = components["schemas"]["AccountPatch"];

// The app's own settings: the same for every portfolio, so outside ["portfolio", …].
const SETTINGS_KEY = ["settings"] as const;

export function useAppSettings() {
  return useQuery({
    queryKey: SETTINGS_KEY,
    queryFn: async () => unwrap(await api.GET("/api/settings")),
  });
}

/**
 * Renames an account, or sets its group or expected report (a null puts the default back).
 * Every number about the portfolio may move with it (a group changes the totals), so the
 * portfolio's queries are all refetched.
 */
export function useUpdateAccount() {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, patch }: { id: number; patch: AccountPatch }) =>
      unwrap(
        await api.PATCH("/api/accounts/{account_id}", {
          params: { ...forPortfolio(portfolioId).params, path: { account_id: id } },
          body: patch,
        }),
      ),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: portfolioKey(portfolioId) });
    },
  });
}

export type AssistantChange = components["schemas"]["AssistantChangeOut"];

/** What members' assistants changed at once in the portfolio's accounts, the newest first. */
export function useAssistantChanges() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "settings", "assistant-changes"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/assistant-changes", forPortfolio(portfolioId))),
  });
}

/** Puts back what was there. Also when refused, all that shows the account is read again. */
export function useUndoChange() {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => {
      unwrapEmpty(
        await api.POST("/api/assistant-changes/{change_id}/undo", {
          params: { ...forPortfolio(portfolioId).params, path: { change_id: id } },
        }),
      );
    },
    onSettled: () => client.invalidateQueries({ queryKey: portfolioKey(portfolioId) }),
  });
}

/** Whether this user is an admin (the local user always is): the only one who may rebuild from the files. */
export function useIsAdmin(): boolean {
  return useMe().data?.is_admin === true;
}

/** Whether a signed-in user (not the local built-in one) is asking: false until it is known. */
export function useIsSignedInUser(): boolean {
  return useMe().data?.is_local === false;
}

/** The latest rebuild, so one already running (the page was reloaded) is followed too. */
function useLastRebuild() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "rebuild-jobs"),
    enabled: portfolioId !== null,
    queryFn: async () => {
      const jobs = unwrap(
        await api.GET("/api/marketdata/jobs", {
          params: { ...forPortfolio(portfolioId).params, query: { kind: "rebuild" } },
        }),
      );
      return jobs[0] ?? null;
    },
  });
}

/** Starts the rebuild and follows its job; everything is refetched once it ends. */
export function useRebuild() {
  const last = useLastRebuild();
  return useJobRunner(
    async (portfolioId) => unwrap(await api.POST("/api/admin/rebuild", forPortfolio(portfolioId))),
    last.data,
  );
}

export type KeyStatus = components["schemas"]["KeyStatusOut"];
export type KeySource = KeyStatus["kind"];
export type KeysBody = components["schemas"]["KeysIn"];

const KEYS_KEY = ["me", "keys"] as const;

/** Which sources the signed-in user has saved keys for (never the keys). Hosted only. */
export function useKeys(enabled: boolean) {
  return useQuery({
    queryKey: KEYS_KEY,
    enabled,
    queryFn: async () => unwrap(await api.GET("/api/me/keys")),
  });
}

/** Saves (or replaces) the keys of a source. The fetch sources and accounts follow from them. */
export function useSaveKeys() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async ({ kind, body }: { kind: KeySource; body: KeysBody }) =>
      unwrap(await api.PUT("/api/me/keys/{kind}", { params: { path: { kind } }, body })),
    onSettled: () => {
      void client.invalidateQueries({ queryKey: KEYS_KEY });
      void client.invalidateQueries({ queryKey: ["portfolio"] });
    },
  });
}

export function useRemoveKeys() {
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (kind: KeySource) => {
      unwrap(await api.DELETE("/api/me/keys/{kind}", { params: { path: { kind } } }));
    },
    onSettled: () => {
      void client.invalidateQueries({ queryKey: KEYS_KEY });
      void client.invalidateQueries({ queryKey: ["portfolio"] });
    },
  });
}

export type Member = components["schemas"]["MemberOut"];
export type Role = Member["role"];

function membersOf(portfolioId: number | null) {
  return { params: { path: { portfolio_id: portfolioId ?? 0 } } };
}

/** The portfolio's members (any member may read them); only asked for on a hosted tik. */
export function useMembers(enabled: boolean) {
  const { portfolioId } = usePortfolioScope();
  const queryKey = useMemo(() => portfolioKey(portfolioId, "settings", "members"), [portfolioId]);
  // With the pending invitations, whose key starts the same: one may have just been accepted.
  useRereadOnNotification(queryKey);
  return useQuery({
    queryKey,
    enabled: enabled && portfolioId !== null,
    queryFn: async () =>
      unwrap(await api.GET("/api/portfolios/{portfolio_id}/members", membersOf(portfolioId))),
  });
}

export type PendingInvitation = components["schemas"]["InvitationOut"];

/** The portfolio's pending invitations: the email and role only. Hosted only, like the members. */
export function useInvitations(enabled: boolean) {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "settings", "members", "invitations"),
    enabled: enabled && portfolioId !== null,
    queryFn: async () =>
      unwrap(await api.GET("/api/portfolios/{portfolio_id}/invitations", membersOf(portfolioId))),
  });
}

/**
 * Invite someone (or cancel that), change a member's role or remove them. A change to your own access moves what the
 * portfolio list says (your role, or the portfolio itself), so that is refetched too, and a
 * portfolio you left drops out of the cache.
 */
export function useMemberChanges() {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const done = async (leftPortfolio: boolean) => {
    if (leftPortfolio) {
      // Nothing of it can be asked again: drop it before the list moves on to another one.
      client.removeQueries({ queryKey: portfolioKey(portfolioId) });
    } else {
      await client.invalidateQueries({
        queryKey: portfolioKey(portfolioId, "settings", "members"),
      });
    }
    await client.invalidateQueries({ queryKey: PORTFOLIOS_KEY });
  };
  const invite = useMutation({
    mutationFn: async (body: { email: string; role: Role }) => {
      unwrapEmpty(
        await api.POST("/api/portfolios/{portfolio_id}/invitations", {
          ...membersOf(portfolioId),
          body,
        }),
      );
    },
    // Also when refused: someone invited may have accepted meanwhile, so the lists moved. An
    // admin's invitation lets the person sign in too.
    onSettled: async () => {
      void client.invalidateQueries({ queryKey: PEOPLE_KEY });
      await done(false);
    },
  });
  const cancelInvitation = useMutation({
    mutationFn: async (invitationId: number) => {
      unwrapEmpty(
        await api.DELETE("/api/portfolios/{portfolio_id}/invitations/{invitation_id}", {
          params: { path: { portfolio_id: portfolioId ?? 0, invitation_id: invitationId } },
        }),
      );
    },
    // Also when refused: it was accepted or declined meanwhile, so the lists moved. One that
    // waited for an admin's approval no longer does.
    onSettled: async () => {
      void client.invalidateQueries({ queryKey: PEOPLE_KEY });
      await done(false);
    },
  });
  const setRole = useMutation({
    mutationFn: async ({ userId, role }: { userId: number; role: Role }) => {
      unwrapEmpty(
        await api.PATCH("/api/portfolios/{portfolio_id}/members/{user_id}", {
          params: { path: { portfolio_id: portfolioId ?? 0, user_id: userId } },
          body: { role },
        }),
      );
    },
    onSuccess: () => done(false),
  });
  const remove = useMutation({
    mutationFn: async ({ userId }: { userId: number; self: boolean }) => {
      unwrapEmpty(
        await api.DELETE("/api/portfolios/{portfolio_id}/members/{user_id}", {
          params: { path: { portfolio_id: portfolioId ?? 0, user_id: userId } },
        }),
      );
    },
    onSuccess: (_data, { self }) => done(self),
  });
  return { invite, cancelInvitation, setRole, remove };
}

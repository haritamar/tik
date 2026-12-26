import {
  type QueryClient,
  useIsMutating,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { type Security, useSecurities } from "../../analytics/queries";
import { api, ApiFailure, unwrap, unwrapEmpty } from "../../api/client";
import {
  forPortfolio,
  importKey,
  MANY_FILES_KEY,
  pendingKey,
  portfolioKey,
  PORTFOLIOS_KEY,
} from "../../api/keys";
import { type PendingImports, pendingImportsOptions, runActive } from "../../api/pendingImports";
import type { components } from "../../api/schema";
import { ME_KEY } from "../../i18n/UserLanguageProvider";
import { usePortfolio } from "../../portfolio/PortfolioProvider";

// The Data page's reads and writes. Every query is keyed under the portfolio (portfolioKey) and
// asks about the portfolio in its key (forPortfolio), so nothing of one portfolio shows under another.

export { type Security, useSecurities };

type Schemas = components["schemas"];
export type Account = Schemas["AccountOut"];
export type AccountHealth = Schemas["AccountHealthOut"];
export type Quiet = Schemas["QuietOut"];
export type Transfers = Schemas["TransfersOut"];
export type TrackLink = Schemas["TrackLinkOut"];
export type ClosedQuestion = Schemas["ClosedOut"];
export type TrackCandidate = Schemas["TrackCandidateOut"];
export type Estimate = Schemas["EstimateOut"];
export type Arrival = Schemas["ArrivalOut"];
export type Pair = Schemas["PairOut"];
export type CashPair = Schemas["CashPairOut"];
export type Proposal = Schemas["ProposalOut"];
export type Unmatched = Schemas["UnmatchedOut"];
export type Answered = Schemas["AnswerOut"];
export type QuietPeriod = Schemas["QuietPeriodOut"];
export type SplitQuestion = Schemas["SplitQuestionOut"];
export type SplitAnswer = Schemas["SplitAnswerOut"];
export type SplitAnswerIn = Schemas["SplitAnswerIn"];
export type TransferOutcome = Schemas["TransferOutcome"];
export type Import = Schemas["ImportOut"];
export type SentFile = components["schemas"]["SentFileOut"];
export type StagedFile = Schemas["StagedFileOut"];
export type PriceFile = Schemas["PriceFileOut"];
export type PriceChoice = Schemas["PriceFileChoiceOut"];
export type TrackFile = Schemas["TrackFileOut"];
export type SavedPriceFile = Schemas["SavedPriceFileOut"];
export type PriceGap = Schemas["PriceGapOut"];
export type MissingData = Schemas["MissingOut"];
export type FundFeeQuestion = Schemas["FundFeeQuestionOut"];
export type TrackFileSuggestion = Schemas["TrackFileSuggestionOut"];
export type RebuildNote = Schemas["RebuildNoteOut"];
export type ImportPatch = Schemas["ImportPatch"];
export type AddedBatch = Schemas["AddedBatchOut"];
export type FileRow = Schemas["FileRowOut"];
export type AddedRow = Schemas["AddedRowOut"];
export type AddedValues = Schemas["AddedValuesOut"];
export type AddedValue = Schemas["AddedValueOut"];
export type AddedSales = Schemas["AddedSalesOut"];
export type AddedSale = Schemas["AddedSaleOut"];
export type AddedMortgage = Schemas["AddedMortgageOut"];
export type AddedFigure = Schemas["AddedFigureOut"];
export type Alike = Schemas["AlikeOut"];
export type StatedTotal = Schemas["StatedTotalOut"];
export type AddedPatch = Schemas["AddedPatch"];
export type SavedBatch = Schemas["SavedBatchOut"];
export type Removal = Schemas["RemovalOut"];
export type RemoveRowsIn = Schemas["RemoveRowsIn"];
export type TransactionType = Schemas["TransactionType"];
export type AccountKind = Schemas["AccountKind"];
export type Institution = Schemas["Institution"];

/** The portfolio the page is about, and whether its user may change it. */
export function usePortfolioScope(): { portfolioId: number | null; canManage: boolean } {
  const { current } = usePortfolio();
  return { portfolioId: current?.id ?? null, canManage: current?.role === "manage" };
}

function owned(portfolioId: number | null, importId: number) {
  return { params: { ...forPortfolio(portfolioId).params, path: { import_id: importId } } };
}

export function useAccounts() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "accounts"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/accounts", forPortfolio(portfolioId))),
  });
}

export function useAccountsHealth() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "health"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/accounts", forPortfolio(portfolioId))),
  });
}

export function useQuietSuggestions() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "quiet"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/quiet", forPortfolio(portfolioId))),
  });
}

/** Quiet periods the user confirmed, to change the answer. */
export function useConfirmedQuiet() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "quiet-confirmed"),
    enabled: portfolioId !== null,
    queryFn: async () =>
      unwrap(await api.GET("/api/health/quiet/confirmed", forPortfolio(portfolioId))),
  });
}

/** Units that changed a lot between two old statements, the price the other way: split or trade? */
export function useSplitQuestions() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "splits"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/splits", forPortfolio(portfolioId))),
  });
}

export function useTransferSuggestions() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "transfers"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/transfers", forPortfolio(portfolioId))),
  });
}

/** Say which currency a security with no known currency is traded in (it can't be changed later). */
export function useSetCurrency(securityId: number) {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (currency: string) =>
      unwrap(
        await api.PATCH("/api/securities/{security_id}", {
          params: { ...forPortfolio(portfolioId).params, path: { security_id: securityId } },
          body: { currency },
        }),
      ),
    // A currency changes what the security is worth: every number of the portfolio is read again.
    onSuccess: () => client.invalidateQueries({ queryKey: portfolioKey(portfolioId) }),
  });
}

/**
 * An administrator's answer to a currency question, whichever portfolio holds the security.
 * `replaces`: the pick being corrected.
 */
export function useAnswerCurrency(securityId: number, replaces: string | null) {
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (currency: string) => {
      unwrapEmpty(
        await api.POST("/api/admin/currency-questions/{security_id}", {
          params: { path: { security_id: securityId } },
          body: { currency, replaces },
        }),
      );
    },
    onSuccess: refresh,
  });
}

/** An administrator's answer about what a report says of a shared security, as it was shown. */
export function useAnswerSecurity(question: Schemas["SecurityQuestionOut"]) {
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (answer: "accept" | "keep") => {
      unwrapEmpty(
        await api.POST("/api/admin/security-questions/{claim_id}", {
          params: { path: { claim_id: question.id } },
          body: {
            answer,
            stored: question.stored,
            merges_with: question.merge?.security_id ?? null,
            settles_kind: question.settles_kind,
            merges_as: question.merge?.merges_as ?? null,
            links: question.links.map((k) => k.url),
          },
        }),
      );
    },
    // Also after a refusal: the question may have closed or changed meanwhile.
    onSettled: refresh,
  });
}

export function useUndoSecurityAnswer() {
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (claimId: number) => {
      unwrapEmpty(
        await api.DELETE("/api/admin/security-questions/{claim_id}/answer", {
          params: { path: { claim_id: claimId } },
        }),
      );
    },
    onSettled: refresh,
  });
}

/** An administrator's answer to a suggested value, as it was shown. */
export function useAnswerSuggestion(question: Schemas["SuggestionQuestionOut"]) {
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (answer: "accept" | "decline") => {
      unwrapEmpty(
        await api.POST("/api/admin/suggestions/{suggestion_id}", {
          params: { path: { suggestion_id: question.id } },
          body: { answer, seen: question.seen },
        }),
      );
    },
    // Also after a refusal: the question may have closed or changed meanwhile.
    onSettled: refresh,
  });
}

export function useUndoSuggestionAnswer() {
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (suggestionId: number) => {
      unwrapEmpty(
        await api.DELETE("/api/admin/suggestions/{suggestion_id}/answer", {
          params: { path: { suggestion_id: suggestionId } },
        }),
      );
    },
    onSettled: refresh,
  });
}

/** Answers that members' assistants suggest, each with its question. Read again on every visit:
 * an assistant sends them while the page may be open elsewhere. */
export function useProposals() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "proposals"),
    enabled: portfolioId !== null,
    staleTime: 0,
    refetchOnWindowFocus: true,
    queryFn: async () => unwrap(await api.GET("/api/proposals", forPortfolio(portfolioId))),
  });
}

/** A suggestion to approve. `another`: the person said that a new property or account is another one
 * than those of the portfolio's that it looks like. */
export type Chosen = Proposal & { another?: boolean };

/** Approve the chosen ones as they are shown; the answer says which couldn't be, and why. */
export function useApproveProposals() {
  const client = useQueryClient();
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (chosen: Chosen[]) =>
      unwrap(
        await api.POST("/api/proposals/approve", {
          ...forPortfolio(portfolioId),
          body: {
            proposals: chosen.map(({ id, seen, another = false }) => ({ id, seen, another })),
          },
        }),
      ),
    onSettled: () => {
      refresh();
      // One can rename the portfolio, and the switcher's list isn't under its key.
      void client.invalidateQueries({ queryKey: PORTFOLIOS_KEY });
    },
  });
}

export function useDeclineProposal() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (proposalId: number) => {
      unwrapEmpty(
        await api.POST("/api/proposals/{proposal_id}/decline", {
          params: { ...forPortfolio(portfolioId).params, path: { proposal_id: proposalId } },
        }),
      );
    },
    onSettled: refresh,
  });
}

/** Files a rebuild needs that are missing, and securities it would merge (Data's heads-up). */
export function useRebuildNotes() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "rebuild-notes"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/rebuild", forPortfolio(portfolioId))),
  });
}

/** Funds and bonds held on days priced between two known prices: a price file from Maya or TASE's
 * site would make them exact. */
export function usePriceGaps() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "price-gaps"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/prices", forPortfolio(portfolioId))),
  });
}

/** What cuts the accounts' history short, each with what would bring the days back. */
export function useMissingData() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "missing"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/missing", forPortfolio(portfolioId))),
  });
}

/** Held funds with no fee figure from any source: each is answered in the security's drawer. */
export function useFundFeeQuestions() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "fund-fees"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/funds", forPortfolio(portfolioId))),
  });
}

/** Pension accounts with no track data to look their balance through by (an optional file). */
export function useTrackFileSuggestions() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "track-files"),
    enabled: portfolioId !== null,
    queryFn: async () =>
      unwrap(await api.GET("/api/health/track-files", forPortfolio(portfolioId))),
  });
}

/** Every unfinished file of the portfolio in one request, polled while the worker has work. */
export function usePendingImports() {
  const { portfolioId } = usePortfolioScope();
  return useQuery(pendingImportsOptions(portfolioId, useQueryClient()));
}

const NO_FILES: Import[] = [];

/** The staged files (with their stored previews): just read, waiting for a step, or held for an answer. */
export function useStagedImports() {
  const pending = usePendingImports();
  return {
    isLoading: pending.isLoading,
    isError: pending.isError,
    error: pending.error,
    data: pending.data ? pending.data.imports.filter((imp) => imp.status === "staged") : undefined,
  };
}

export { importKey };

/** Puts a file's new state into the list the page reads (and its own key). */
function putImport(client: QueryClient, portfolioId: number | null, imp: Import) {
  client.setQueryData(importKey(portfolioId, imp.id), imp);
  client.setQueryData<PendingImports>(pendingKey(portfolioId), (old) =>
    old ? { ...old, imports: old.imports.map((i) => (i.id === imp.id ? imp : i)) } : old,
  );
}

/** Takes a file out of the list the page reads (it is gone, or saved elsewhere). */
function dropImport(client: QueryClient, portfolioId: number | null, importId: number) {
  client.removeQueries({ queryKey: importKey(portfolioId, importId) });
  client.setQueryData<PendingImports>(pendingKey(portfolioId), (old) =>
    old ? { ...old, imports: old.imports.filter((i) => i.id !== importId) } : old,
  );
}

/**
 * Every staged import with its stored preview, from the one list request (the held files'
 * questions need the previews). A file whose preview is being recomputed keeps its old one.
 */
export function useStagedPreviews(): { imports: Import[]; isLoading: boolean; isError: boolean } {
  const staged = useStagedImports();
  return {
    imports: staged.data ?? NO_FILES,
    isLoading: staged.isLoading,
    isError: staged.isError,
  };
}

/**
 * After a change: everything about the portfolio may have moved, so it is all refetched.
 * Not awaited, so a caller's own onSuccess (showing what was recorded) runs before the
 * answered suggestion leaves the lists.
 */
function useRefresh() {
  const client = useQueryClient();
  const { portfolioId } = usePortfolioScope();
  return () => {
    void client.invalidateQueries({ queryKey: portfolioKey(portfolioId) });
  };
}

/** A request that got no answer, or that the server broke on: it may even have gone through. */
function noVerdict(e: unknown): e is ApiFailure {
  return e instanceof ApiFailure && (e.status === null || e.status >= 500);
}

/** A file's own row in the upload result, for a failure that has nothing to do with the others. */
function failedFile(file: File, code: string): StagedFile {
  return {
    file_name: file.name,
    kind: "report",
    staged: null,
    error: { code, message: file.name, details: {} },
  };
}

/**
 * A file too big for a request (hosted: Cloud Run refuses bodies over 32 MiB): ask for a signed
 * URL, PUT the file to the bucket with it, then have the server read it from there. A failure is
 * that file's own error row, like any other.
 */
async function uploadThroughBucket(
  file: File,
  scope: ReturnType<typeof forPortfolio>,
): Promise<StagedFile> {
  try {
    const target = unwrap(
      await api.POST("/api/imports/upload-url", {
        ...scope,
        body: { file_name: file.name, size: file.size },
      }),
    );
    let put: Response;
    try {
      put = await globalThis.fetch(
        new Request(target.url, {
          method: "PUT",
          headers: { ...target.headers, "Content-Type": target.content_type },
          body: file,
        }),
      );
    } catch {
      return failedFile(file, "upload_failed");
    }
    if (!put.ok) return failedFile(file, "upload_failed");
    return unwrap(
      await api.POST("/api/imports/from-staging", {
        ...scope,
        body: { object: target.object, file_name: file.name, modified: file.lastModified },
      }),
    );
  } catch (e) {
    if (e instanceof ApiFailure && e.status !== null && e.status < 500 && e.status !== 401)
      return failedFile(file, e.code);
    throw e;
  }
}

/**
 * Uploads files one per request (hosted, a request body has a size cap), each with its
 * last-modified time, which dates a holdings report that doesn't state its own date. A file
 * above the server's direct cap (`/me`: hosted only) goes through the bucket instead. A request
 * that got no answer or crashed is that file's own failure: the files after it still go.
 */
export function useUpload() {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const refresh = useRefresh();
  const mutationKey = [...MANY_FILES_KEY, "upload", portfolioId];
  const running = useIsMutating({ mutationKey }) > 0;
  const [progress, setProgress] = useState<{ n: number; count: number } | null>(null);
  const send = async (file: File, directMax: number | null): Promise<StagedFile[]> => {
    try {
      if (directMax !== null && file.size > directMax)
        return [await uploadThroughBucket(file, forPortfolio(portfolioId))];
      return unwrap(
        await api.POST("/api/imports", {
          ...forPortfolio(portfolioId),
          body: { files: [file as unknown as string], modified: [file.lastModified] },
          bodySerializer: () => {
            const form = new FormData();
            form.append("files", file, file.name);
            form.append("modified", String(file.lastModified));
            return form;
          },
        }),
      );
    } catch (e) {
      if (!noVerdict(e)) throw e;
      return [failedFile(file, e.status === null ? "upload_failed" : "internal_error")];
    }
  };
  const mutation = useMutation({
    mutationKey,
    mutationFn: async (files: File[]): Promise<StagedFile[]> => {
      const out: StagedFile[] = [];
      // The cap is the server's to say: wait for it rather than assume there is none.
      const me = await client
        .query({
          queryKey: ME_KEY,
          staleTime: "static",
          queryFn: async () => unwrap(await api.GET("/api/me")),
        })
        .catch(() => null);
      const directMax = me?.direct_upload_max_bytes ?? null;
      for (const [i, file] of files.entries()) {
        setProgress({ n: i + 1, count: files.length });
        for (const staged of await send(file, directMax)) {
          out.push(staged);
        }
      }
      return out;
    },
    onSettled: () => {
      setProgress(null);
      refresh();
    },
  });
  // `progress`: which file is being sent. `running`: also an upload started before leaving the page.
  return { ...mutation, progress, running };
}

/** The preview of a price file uploaded earlier, for the bond the person says it is for. */
export function usePreviewPriceFile(key: string) {
  const { portfolioId } = usePortfolioScope();
  return useMutation({
    mutationFn: async (securityId: number) =>
      unwrap(
        await api.GET("/api/imports/prices/{key}", {
          params: {
            ...forPortfolio(portfolioId).params,
            path: { key },
            query: { security_id: securityId },
          },
        }),
      ),
  });
}

/** The bonds' price files this portfolio saved, for who may take one back. */
export function useSavedPriceFiles(enabled: boolean) {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "price-files"),
    enabled: enabled && portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/imports/prices", forPortfolio(portfolioId))),
  });
}

/** What a saved price file says of itself: its title and its days. */
export function usePriceFileDetails(key: string, enabled: boolean) {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "price-files", key),
    enabled: enabled && portfolioId !== null,
    queryFn: async () =>
      unwrap(
        await api.GET("/api/imports/prices/{key}", {
          params: { ...forPortfolio(portfolioId).params, path: { key } },
        }),
      ),
  });
}

/** Takes a saved price file back: its days go, and it can be saved for another bond. */
export function useTakeBackPriceFile(key: string) {
  const refresh = useRefresh();
  const { portfolioId } = usePortfolioScope();
  return useMutation({
    mutationFn: async () => {
      unwrapEmpty(
        await api.DELETE("/api/imports/prices/{key}", {
          params: { ...forPortfolio(portfolioId).params, path: { key } },
        }),
      );
    },
    onSuccess: refresh,
  });
}

/** Stores the new days of a price file uploaded earlier, by the key of its preview. A bond's file
 * doesn't say its security's number, so the one its preview was for goes with it. */
export function useCommitPriceFile({ key, source, security_id }: PriceFile) {
  const refresh = useRefresh();
  const { portfolioId } = usePortfolioScope();
  return useMutation({
    mutationFn: async () =>
      unwrap(
        await api.POST("/api/imports/prices/{key}/commit", {
          params: {
            ...forPortfolio(portfolioId).params,
            path: { key },
            ...(source === "tase_file" && { query: { security_id } }),
          },
        }),
      ),
    onSuccess: refresh,
  });
}

/** The price files and lists of homes sold that an assistant sent and that wait. */
export function useSentFiles() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "sent-files"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/imports/sent", forPortfolio(portfolioId))),
  });
}

/** Reads one of them again: what an upload of the same file answers. */
export function useReadSentFile(fileId: number) {
  const { portfolioId } = usePortfolioScope();
  return useMutation({
    mutationFn: async () =>
      unwrap(
        await api.GET("/api/imports/sent/{file_id}", {
          params: { ...forPortfolio(portfolioId).params, path: { file_id: fileId } },
        }),
      ),
  });
}

export function useDiscardSentFile() {
  const refresh = useRefresh();
  const { portfolioId } = usePortfolioScope();
  return useMutation({
    mutationFn: async (fileId: number) => {
      unwrapEmpty(
        await api.DELETE("/api/imports/sent/{file_id}", {
          params: { ...forPortfolio(portfolioId).params, path: { file_id: fileId } },
        }),
      );
    },
    onSettled: refresh,
  });
}

/** Stores a pension track file uploaded earlier, by the key of its preview. */
export function useCommitTrackFile(key: string) {
  const refresh = useRefresh();
  const { portfolioId } = usePortfolioScope();
  return useMutation({
    mutationFn: async () =>
      unwrap(
        await api.POST("/api/imports/tracks/{key}/commit", {
          params: { ...forPortfolio(portfolioId).params, path: { key } },
        }),
      ),
    onSuccess: refresh,
  });
}

/**
 * Settles a step of a staged file. Its steps can be answered without waiting for each other, so
 * the changes of one file are sent one at a time, in order (`scope`): otherwise the answer to an
 * earlier one could arrive last and put back a step just settled.
 */
export function useUpdateImport(importId: number) {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const refresh = useRefresh();
  return useMutation({
    scope: { id: `import-${String(importId)}` },
    mutationFn: async (body: ImportPatch) =>
      unwrap(
        await api.PATCH("/api/imports/{import_id}", {
          ...owned(portfolioId, importId),
          body,
        }),
      ),
    onSuccess: (imp) => {
      putImport(client, portfolioId, imp);
      refresh();
    },
  });
}

/**
 * One import with its preview made with the rights of whoever reads it. The list the page reads
 * leaves out the rows of a batch an assistant prepared, so the card of a batch opens this one.
 */
export function useImport(importId: number, enabled: boolean) {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: importKey(portfolioId, importId),
    enabled: enabled && portfolioId !== null,
    queryFn: async () =>
      unwrap(await api.GET("/api/imports/{import_id}", owned(portfolioId, importId))),
  });
}

/**
 * Answers about the rows of a batch (or of a manual file) that waits: rows left out, the same movement or not, the
 * totals seen. Sent one at a time, in order, like the answers about a file. The new preview
 * goes into the caches; one that no longer fits (409) is read again.
 */
export function useAnswerAdded(importId: number) {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const refresh = useRefresh();
  return useMutation({
    scope: { id: `import-${String(importId)}` },
    mutationFn: async (body: AddedPatch) =>
      unwrap(
        await api.PATCH("/api/imports/{import_id}/added", {
          ...owned(portfolioId, importId),
          body,
        }),
      ),
    onError: async (e) => {
      if (e instanceof ApiFailure && e.code === "preview_changed") {
        await client.invalidateQueries({ queryKey: importKey(portfolioId, importId) });
        await client.invalidateQueries({ queryKey: pendingKey(portfolioId) });
      }
    },
    onSuccess: (imp) => {
      putImport(client, portfolioId, imp);
      refresh();
    },
  });
}

/** The saved batches of rows that assistants prepared (the list is read again after any change). */
export function useSavedBatches() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "added-batches"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/imports/added", forPortfolio(portfolioId))),
  });
}

/** What removing a saved batch's rows does, read when the person asks to remove them. */
export function useRemovalPreview(importId: number, enabled: boolean) {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "removal", importId),
    enabled: enabled && portfolioId !== null,
    // What was shown is what the token stands for: no reading it again in the background.
    gcTime: 0,
    staleTime: Infinity,
    retry: false,
    queryFn: async () =>
      unwrap(await api.GET("/api/imports/{import_id}/removal", owned(portfolioId, importId))),
  });
}

/** Removes the rows of a saved batch, as seen (`seen`), with the rows to add back. */
export function useRemoveRows(importId: number) {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (body: RemoveRowsIn) => {
      unwrapEmpty(
        await api.POST("/api/imports/{import_id}/remove-rows", {
          ...owned(portfolioId, importId),
          body,
        }),
      );
    },
    onError: async (e) => {
      if (e instanceof ApiFailure && e.code === "preview_changed")
        await client.invalidateQueries({
          queryKey: portfolioKey(portfolioId, "data", "removal", importId),
        });
    },
    onSuccess: refresh,
  });
}

export function useCommitImport(importId: number) {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const refresh = useRefresh();
  return useMutation({
    /** `seen`: the token of the preview on the screen. */
    mutationFn: async ({
      confirmRemovals,
      seen,
    }: {
      confirmRemovals: boolean;
      seen: string | null;
    }) =>
      unwrap(
        await api.POST("/api/imports/{import_id}/commit", {
          ...owned(portfolioId, importId),
          body: { confirm_removals: confirmRemovals, seen },
        }),
      ),
    onError: async (e) => {
      // What it does changed: show the preview as it is now.
      if (e instanceof ApiFailure && e.code === "preview_changed") {
        await client.invalidateQueries({ queryKey: importKey(portfolioId, importId) });
        await client.invalidateQueries({ queryKey: pendingKey(portfolioId) });
      }
    },
    onSuccess: (imp) => {
      putImport(client, portfolioId, imp);
      refresh();
    },
  });
}

/** The files approved together, and how far the server's worker has got (from the pending list). */
export type ApproveRun = components["schemas"]["ImportRunOut"];

/** A finished run is shown for this long after it ended (there is no way to dismiss it). */
const RESULT_KEPT_MS = 60 * 60 * 1000;

/**
 * Approves the given ready files in one request: the server saves them one by one, in its own
 * order, whether or not this page stays open. Each goes with the token of the preview the user
 * saw; one whose preview is being recomputed is left out. The run's progress is read from the
 * pending list (`run`), so a reload or another tab shows it too: nothing of it lives here.
 */
export function useApproveReady() {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const pending = usePendingImports();
  const mutation = useMutation({
    mutationFn: async (ready: Import[]) => {
      const files = ready.flatMap((imp) =>
        imp.preview && !imp.preview_outdated && !imp.in_run
          ? [{ id: imp.id, seen: imp.preview.token }]
          : [],
      );
      return unwrap(
        await api.POST("/api/imports/approve", { ...forPortfolio(portfolioId), body: { files } }),
      );
    },
    // The run is read back from the list (also after a refusal, which means one is running).
    onSettled: () => client.invalidateQueries({ queryKey: pendingKey(portfolioId) }),
  });
  const run = pending.data?.run ?? null;
  const active = runActive(pending.data);
  // A finished run's result is shown only for a short while, or one this page saw running.
  const [saw, setSaw] = useState<number | null>(null);
  const [opened] = useState(() => Date.now());
  if (active && run && saw !== run.id) setSaw(run.id);
  const recent = run?.finished_at != null && Date.parse(run.finished_at) > opened - RESULT_KEPT_MS;
  // A refusal ("a run is going") is answered once that run ends.
  const wasActive = useRef(false);
  const { reset } = mutation;
  useEffect(() => {
    if (wasActive.current && !active) reset();
    wasActive.current = active;
  }, [active, reset]);
  // Between the request and the run showing in the list, the run before it isn't this one.
  const shown = !(mutation.isPending && !active) && run && (active || recent || saw === run.id);
  return {
    approve: mutation.mutate,
    error: mutation.error,
    running: mutation.isPending || active,
    run: shown ? run : null,
  };
}

/** The user doesn't want a file tik couldn't read kept (hosted: it is held for 30 days). */
export function useDeclineKeptFile() {
  const { portfolioId } = usePortfolioScope();
  return useMutation({
    mutationFn: async (errorId: number) => {
      const result = await api.DELETE("/api/errors/{error_id}/file", {
        params: { ...forPortfolio(portfolioId).params, path: { error_id: errorId } },
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
  });
}

export function useDiscardImport(importId: number) {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async () => {
      const result = await api.DELETE("/api/imports/{import_id}", {
        ...owned(portfolioId, importId),
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: () => {
      // Gone: drop it before the refetch, so its card can't flash an error meanwhile.
      dropImport(client, portfolioId, importId);
      refresh();
    },
  });
}

export function useConfirmQuiet() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (body: Schemas["QuietIn"]) => {
      const result = await api.POST("/api/health/quiet", { ...forPortfolio(portfolioId), body });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: refresh,
  });
}

export function useAnswerSplit() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (body: SplitAnswerIn) => {
      const result = await api.POST("/api/health/splits", { ...forPortfolio(portfolioId), body });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: refresh,
  });
}

export function useConfirmPair() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (body: Schemas["PairIn"]) => {
      const result = await api.POST("/api/health/transfers/pairs", {
        ...forPortfolio(portfolioId),
        body,
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: refresh,
  });
}

export function useConfirmArrival() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (body: Schemas["ArrivalIn"]) => {
      const result = await api.POST("/api/health/transfers/arrivals", {
        ...forPortfolio(portfolioId),
        body,
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: refresh,
  });
}

/** Each pension account's investment track: the question and the answer. */
export function useTrackLinks() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "tracks"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/tracks", forPortfolio(portfolioId))),
  });
}

/** Link an account to a track, or say none of the listed tracks (`track_id` null). */
export function useAnswerTrackLink() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async ({ accountId, trackId }: { accountId: number; trackId: number | null }) => {
      const result = await api.PUT("/api/health/tracks/{account_id}", {
        params: { ...forPortfolio(portfolioId).params, path: { account_id: accountId } },
        body: { track_id: trackId },
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: refresh,
  });
}

/** Takes back the answer: the estimate goes and the question returns. */
export function useUndoTrackLink() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (accountId: number) => {
      const result = await api.DELETE("/api/health/tracks/{account_id}", {
        params: { ...forPortfolio(portfolioId).params, path: { account_id: accountId } },
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: refresh,
  });
}

/** Accounts whose data ends empty and overdue (to ask if closed), and those answered. */
export function useClosedQuestions() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "closed"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/health/closed", forPortfolio(portfolioId))),
  });
}

/** Say an emptied account is closed (or keeps expecting reports), for the data shown. */
export function useAnswerClosed() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async ({
      accountId,
      closed,
      dataAsOf,
    }: {
      accountId: number;
      closed: boolean;
      dataAsOf: string;
    }) => {
      const result = await api.PUT("/api/health/closed/{account_id}", {
        params: { ...forPortfolio(portfolioId).params, path: { account_id: accountId } },
        body: { closed, data_as_of: dataAsOf },
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    // Also after a refusal: the data moved, so the card must be read again, not resent.
    onSettled: refresh,
  });
}

/** Takes back the answer: the question returns while the account still ends empty and overdue. */
export function useUndoClosed() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (accountId: number) => {
      const result = await api.DELETE("/api/health/closed/{account_id}", {
        params: { ...forPortfolio(portfolioId).params, path: { account_id: accountId } },
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSettled: refresh,
  });
}

/** Yes (one fund: the two are joined for good) or no (different: never asked again). */
export function useAnswerSameFund() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (body: Schemas["SameFundIn"]) => {
      const result = await api.POST("/api/health/same-funds", {
        ...forPortfolio(portfolioId),
        body,
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    // Also after a refusal: the question may have closed meanwhile. After a yes, the allocation
    // and everything else that read the two entries is read again.
    onSettled: refresh,
  });
}

/** Say what a security that no list has is, or change that answer (`replaces`: the one shown). */
export function useAnswerKind() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (body: Schemas["KindIn"]) => {
      const result = await api.POST("/api/health/kinds", { ...forPortfolio(portfolioId), body });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    // Also after a refusal: the question may have closed meanwhile.
    onSettled: refresh,
  });
}

/** Units no account received: sold, given away, or moved to an account not in tik. */
export function useRecordOutcome() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (body: Schemas["OutcomeIn"]) => {
      const result = await api.POST("/api/health/transfers/outcomes", {
        ...forPortfolio(portfolioId),
        body,
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: refresh,
  });
}

/** Takes back an answer about a transfer out (a pair, an arrival or an outcome). */
export function useUndoTransfer() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (outId: number) => {
      const result = await api.DELETE("/api/health/transfers/answers/{out_id}", {
        params: { ...forPortfolio(portfolioId).params, path: { out_id: outId } },
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: refresh,
  });
}

/** Takes back a confirmed quiet period: its days are a gap again. */
export function useUndoQuiet() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (quietId: number) => {
      const result = await api.DELETE("/api/health/quiet/{quiet_id}", {
        params: { ...forPortfolio(portfolioId).params, path: { quiet_id: quietId } },
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: refresh,
  });
}

/** Takes back an answer about a split: the change is asked about again. */
export function useUndoSplit() {
  const { portfolioId } = usePortfolioScope();
  const refresh = useRefresh();
  return useMutation({
    mutationFn: async (changeId: number) => {
      const result = await api.DELETE("/api/health/splits/{change_id}", {
        params: { ...forPortfolio(portfolioId).params, path: { change_id: changeId } },
      });
      if (!result.response.ok) unwrap({ ...result, data: undefined });
    },
    onSuccess: refresh,
  });
}

// Background jobs: a market data refresh, or a fetch from a broker's API. The page starts one,
// polls it while it runs, and refetches everything once it ends.

export type Job = Schemas["JobOut"];
export type FetchSource = "kraken" | "ibkr";

const JOB_POLL_MS = 1500;

export function jobActive(job: Pick<Job, "status"> | undefined): boolean {
  return job?.status === "pending" || job?.status === "running";
}

/** The latest market data refresh, to say when prices were last brought up to date. */
export function useLastRefresh() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "refresh-jobs"),
    enabled: portfolioId !== null,
    queryFn: async () => {
      const jobs = unwrap(
        await api.GET("/api/marketdata/jobs", {
          params: { ...forPortfolio(portfolioId).params, query: { kind: "marketdata_refresh" } },
        }),
      );
      return jobs[0] ?? null;
    },
  });
}

function useJob(jobId: number | null) {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "job", jobId),
    enabled: portfolioId !== null && jobId !== null,
    queryFn: async () =>
      unwrap(
        await api.GET("/api/marketdata/jobs/{job_id}", {
          params: { ...forPortfolio(portfolioId).params, path: { job_id: jobId ?? 0 } },
        }),
      ),
    refetchInterval: (query) => (jobActive(query.state.data) ? JOB_POLL_MS : false),
  });
}

/**
 * Starts a job and follows it. `adopt` is a job that may already be running (a refresh at app
 * start), which is followed the same way. When the job ends, everything about the portfolio
 * is refetched (new prices, a new staged file) and `onDone` hears the outcome.
 */
export function useJobRunner(
  start: (portfolioId: number | null) => Promise<Job>,
  adopt?: Job | null,
  onDone?: (job: Job) => void | Promise<void>,
) {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const [jobId, setJobId] = useState<number | null>(null);
  const handled = useRef<number | null>(null);
  const starter = useMutation({
    mutationFn: () => start(portfolioId),
    onSuccess: (job) => {
      setJobId(job.id);
    },
  });
  const following = jobId ?? (adopt && jobActive(adopt) ? adopt.id : null);
  const polled = useJob(following);
  const job = polled.data ?? (starter.data?.id === following ? starter.data : null);
  const ended = job !== null && !jobActive(job);
  useEffect(() => {
    if (!job || !ended || handled.current === job.id) return;
    handled.current = job.id;
    void (async () => {
      await client.invalidateQueries({ queryKey: portfolioKey(portfolioId) });
      await onDone?.(job);
    })();
  }, [job, ended, client, portfolioId, onDone]);
  return {
    start: () => {
      starter.mutate();
    },
    job,
    /** Starting or following a job that hasn't ended. */
    running: starter.isPending || (following !== null && !ended),
    startError: starter.isError ? starter.error : null,
    /** A job started here (not just adopted) that has ended. */
    finished: ended && jobId !== null,
  };
}

export function useRefreshMarketData() {
  const last = useLastRefresh();
  const runner = useJobRunner(
    async (portfolioId) =>
      unwrap(await api.POST("/api/marketdata/refresh", forPortfolio(portfolioId))),
    last.data,
  );
  return { ...runner, last: last.data ?? null };
}

export function useFetchReport(source: FetchSource, onDone: (job: Job) => void | Promise<void>) {
  return useJobRunner(
    async (portfolioId) =>
      unwrap(
        await api.POST("/api/imports/fetch/{source}", {
          params: { ...forPortfolio(portfolioId).params, path: { source } },
        }),
      ),
    null,
    onDone,
  );
}

/** Which API sources the server has keys for, and this portfolio's account fetched from each. */
export function useFetchSources() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "fetchSources"),
    enabled: portfolioId !== null,
    queryFn: async () =>
      unwrap(await api.GET("/api/imports/fetch/sources", forPortfolio(portfolioId))),
  });
}

/** The portfolio's properties, for what their mortgages still ask for (a notice, a check). */
export function useMortgageProperties() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "data", "mortgage-notices"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/properties", forPortfolio(portfolioId))),
  });
}

/** Stop suggesting the monthly notices that are missing now (the bank may not offer old ones). */
export function useDismissMortgageNotices(accountId: number) {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: async () =>
      unwrap(
        await api.POST("/api/properties/{account_id}/notices/dismiss", {
          params: { ...forPortfolio(portfolioId).params, path: { account_id: accountId } },
        }),
      ),
    onSuccess: () => client.invalidateQueries({ queryKey: portfolioKey(portfolioId, "data") }),
  });
}

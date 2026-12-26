import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { api, unwrap, unwrapEmpty } from "../../api/client";
import { forPortfolio, portfolioKey } from "../../api/keys";
import type { components } from "../../api/schema";
import { subtractDecimals } from "../../lib/decimal";
import { usePortfolioScope } from "../dataPage/dataApi";

type S = components["schemas"];
export type Property = S["PropertyOut"];
export type PropertyFigures = S["PropertyFiguresOut"];
export type PropertyPeriod = S["PropertyPeriodOut"];
export type PropertyIn = S["PropertyIn"];
export type PropertyPatch = S["PropertyPatch"];
export type PropertyValue = S["PropertyValueOut"];
export type PropertyValueIn = S["PropertyValueIn"];
export type Sale = S["SaleOut"];
export type SalesIn = S["SalesIn"];
export type SalesFile = S["SalesFileOut"];
export type Comparison = S["ComparisonOut"];
export type PropertyTrial = S["PropertyTrialOut"];
export type Places = S["PlacesOut"];

export function useProperties() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "properties"),
    enabled: portfolioId !== null,
    queryFn: async () => unwrap(await api.GET("/api/properties", forPortfolio(portfolioId))),
    // An address is looked up in the background, usually within seconds.
    refetchInterval: (query) =>
      query.state.data?.some((p) => p.location.check === "waiting") ? 3000 : false,
  });
}

export function usePropertyFigures() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "analytics", "properties"),
    enabled: portfolioId !== null,
    queryFn: async () =>
      unwrap(await api.GET("/api/analytics/properties", forPortfolio(portfolioId))),
  });
}

/** The towns and areas with a house-price index: the same for everyone until tik is updated. */
export function usePlaces() {
  const { portfolioId } = usePortfolioScope();
  return useQuery({
    queryKey: portfolioKey(portfolioId, "places"),
    enabled: portfolioId !== null,
    staleTime: Infinity,
    queryFn: async () => unwrap(await api.GET("/api/properties/places", forPortfolio(portfolioId))),
  });
}

/** A change to a property: every figure of the portfolio may move with it, so all are refetched. */
function usePropertyChange<V>(change: (header: ReturnType<typeof forPortfolio>, v: V) => unknown) {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  return useMutation({
    mutationFn: async (v: V) => {
      await change(forPortfolio(portfolioId), v);
    },
    onSettled: () => client.invalidateQueries({ queryKey: portfolioKey(portfolioId) }),
  });
}

/** Reads a property as last fetched: after a change settles, as it is now. */
export function useLatestProperty() {
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  return (id: number) =>
    client
      .getQueryData<Property[]>(portfolioKey(portfolioId, "properties"))
      ?.find((p) => p.account_id === id);
}

export function useSaveProperty() {
  return usePropertyChange(
    async (
      { params },
      save: { id: null; body: PropertyIn } | { id: number; body: PropertyPatch },
    ) =>
      save.id === null
        ? unwrap(await api.POST("/api/properties", { params, body: save.body }))
        : unwrap(
            await api.PATCH("/api/properties/{account_id}", {
              params: { ...params, path: { account_id: save.id } },
              body: save.body,
            }),
          ),
  );
}

/** Deletes a property and the `rows` recorded on it: the number the user was asked about. */
export function useDeleteProperty() {
  return usePropertyChange(async ({ params }, { id, rows }: { id: number; rows: number }) => {
    unwrapEmpty(
      await api.DELETE("/api/properties/{account_id}", {
        params: { ...params, path: { account_id: id }, query: { rows } },
      }),
    );
  });
}

/** Adds a value, or corrects the one with `valueId`. */
export function useSaveValue(id: number) {
  return usePropertyChange(
    async ({ params }, { valueId, body }: { valueId: number | null; body: PropertyValueIn }) =>
      valueId === null
        ? unwrap(
            await api.POST("/api/properties/{account_id}/values", {
              params: { ...params, path: { account_id: id } },
              body,
            }),
          )
        : unwrap(
            await api.PUT("/api/properties/{account_id}/values/{value_id}", {
              params: { ...params, path: { account_id: id, value_id: valueId } },
              body,
            }),
          ),
  );
}

/** What sales of similar homes say the property is worth. Nothing is saved, so no figure moves. */
export function usePreviewSales(id: number) {
  const { portfolioId } = usePortfolioScope();
  return useMutation({
    mutationFn: async (body: SalesIn) =>
      unwrap(
        await api.POST("/api/properties/{account_id}/sales/preview", {
          params: { ...forPortfolio(portfolioId).params, path: { account_id: id } },
          body,
        }),
      ),
  });
}

/** What another value would make of the property's figures. Nothing is saved, so no figure moves. */
export function useTryValue(id: number) {
  const { portfolioId } = usePortfolioScope();
  return useMutation({
    mutationFn: async (body: S["PropertyTrialIn"]) =>
      unwrap(
        await api.POST("/api/properties/{account_id}/trial", {
          params: { ...forPortfolio(portfolioId).params, path: { account_id: id } },
          body,
        }),
      ),
  });
}

/** Reads the Tax Authority's deals export into sales for the form. Nothing is saved. */
export function useReadSalesFile(id: number) {
  const { portfolioId } = usePortfolioScope();
  return useMutation({
    mutationFn: async (file: File) =>
      unwrap(
        await api.POST("/api/properties/{account_id}/sales/file", {
          params: { ...forPortfolio(portfolioId).params, path: { account_id: id } },
          body: { file: file as unknown as string },
          bodySerializer: () => {
            const form = new FormData();
            form.append("file", file, file.name);
            return form;
          },
        }),
      ),
  });
}

/** Saves the estimate that was shown, with the checks that were answered. */
export function useSaveSales(id: number) {
  return usePropertyChange(async ({ params }, body: S["SalesSaveIn"]) =>
    unwrap(
      await api.POST("/api/properties/{account_id}/sales", {
        params: { ...params, path: { account_id: id } },
        body,
      }),
    ),
  );
}

export function useDeleteValue(id: number) {
  return usePropertyChange(async ({ params }, valueId: number) =>
    unwrap(
      await api.DELETE("/api/properties/{account_id}/values/{value_id}", {
        params: { ...params, path: { account_id: id, value_id: valueId } },
      }),
    ),
  );
}

/** Has the address looked up. */
export function useCheckAddress(id: number) {
  return usePropertyChange<null>(async ({ params }) =>
    unwrap(
      await api.POST("/api/properties/{account_id}/address", {
        params: { ...params, path: { account_id: id } },
      }),
    ),
  );
}

/** Says whether the suggested address is the property's. */
export function useAnswerAddress(id: number) {
  return usePropertyChange(async ({ params }, body: S["AddressAnswerIn"]) =>
    unwrap(
      await api.PUT("/api/properties/{account_id}/address", {
        params: { ...params, path: { account_id: id } },
        body,
      }),
    ),
  );
}

/** The value a property starts from: its purchase, or without one the earliest. */
export function startOf(property: Property): PropertyValue | undefined {
  return property.values.find((v) => v.kind === "purchase") ?? property.values[0];
}

/** An amount as typed ("1,250,000") as the API takes it; null when it isn't a positive one. */
export function amountOf(text: string): string | null {
  const plain = text.replace(/[,\s₪$]/g, "");
  return /^\d+(\.\d{1,2})?$/.test(plain) && /[1-9]/.test(plain) ? plain : null;
}

/** Whether a decimal string from the API isn't zero. */
export function isSome(amount: string): boolean {
  return /[1-9]/.test(amount);
}

/** What is owed on a property's mortgage: what is owed in all, less the part still to pay the
 * seller of the price. Null while what is owed isn't known. */
export function mortgageOwed(estimate: {
  owed: string | null;
  owed_to_seller: string;
}): string | null {
  return estimate.owed === null
    ? null
    : (subtractDecimals(estimate.owed, estimate.owed_to_seller) ?? estimate.owed);
}

/** Whether a bank's statement says that something is still owed on its mortgage. */
export function owesOn({ estimate }: Property): boolean {
  if (!estimate || estimate.mortgage_as_of === null) return false;
  const owed = mortgageOwed(estimate);
  return owed !== null && isSome(owed);
}

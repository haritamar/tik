// A home's block, parcel and sub-parcel in Israel's land registry, as the API writes them:
// "10001-20-3", or "10001-20" with no sub-parcel (backend: `tik/land_parcel.py`).

/** Whether both are known, with the same block and parcel. */
export function sameBuilding(a: string | null | undefined, b: string | null): boolean {
  if (a == null || b === null) return false;
  const [block, parcel] = a.split("-");
  const other = b.split("-");
  return block === other[0] && parcel === other[1];
}

/** The sales in the property's building first, else in the order they had. */
export function nearestFirst<T extends { land_parcel?: string | null }>(
  sales: T[],
  own: string | null,
): T[] {
  const there = (sale: T) => sameBuilding(sale.land_parcel, own);
  return [...sales.filter(there), ...sales.filter((s) => !there(s))];
}

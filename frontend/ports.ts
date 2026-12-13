/**
 * Every port the dev and e2e servers use, in one place.
 *
 * `TIK_PORT_BASE` unset (or empty): the classic ports (dev 8000/5173, e2e 8123-8127), as in the
 * main checkout and CI. Set: each port is the base plus its offset below. The justfile sets the
 * base for every git worktree other than the main checkout (from a hash of its path), so
 * sessions in different worktrees never share a port. A base owns the ten ports base..base+9.
 */
const OFFSETS = {
  api: 0, // `just dev`: uvicorn
  vite: 1, // `just dev`: Vite, proxying /api to the API
  e2e: 3, // `just e2e`: the main server
  import: 4, // imports write data, so a server of their own
  seeded: 5, // a synthetic portfolio imported through the CLI
  answers: 6, // a fresh server for answering questions
  demo: 7, // the demo portfolio, and no other
} as const;

const CLASSIC = {
  api: 8000,
  vite: 5173,
  e2e: 8123,
  import: 8124,
  seeded: 8125,
  answers: 8126,
  demo: 8127,
};

const raw = process.env["TIK_PORT_BASE"];
const base = raw ? Number(raw) : null;
if (base !== null && !(Number.isInteger(base) && base >= 1024 && base <= 65526)) {
  throw new Error(`TIK_PORT_BASE must be an integer from 1024 to 65526, got "${String(raw)}"`);
}

export const PORTS: Record<keyof typeof OFFSETS, number> =
  base === null
    ? CLASSIC
    : (Object.fromEntries(Object.entries(OFFSETS).map(([k, v]) => [k, base + v])) as Record<
        keyof typeof OFFSETS,
        number
      >);

export const origin = (port: number): string => `http://127.0.0.1:${String(port)}`;

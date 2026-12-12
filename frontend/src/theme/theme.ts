import {
  createTheme,
  type CSSVariablesResolver,
  localStorageColorSchemeManager,
  type MantineColorsTuple,
} from "@mantine/core";

// The only place colors are written as hex: components use the tokens below
// (`var(--tik-…)`) or Mantine's color props, so both themes stay in step.

const indigo: MantineColorsTuple = [
  "#EEF2FF",
  "#E0E7FF",
  "#C7D2FE",
  "#A5B4FC",
  "#818CF8",
  "#6366F1",
  "#4F46E5",
  "#4338CA",
  "#3730A3",
  "#312E81",
];

export const COLOR_SCHEME_KEY = "tik-color-scheme";

export const colorSchemeManager = localStorageColorSchemeManager({ key: COLOR_SCHEME_KEY });

export const theme = createTheme({
  primaryColor: "indigo",
  primaryShade: { light: 6, dark: 4 },
  colors: { indigo },
  autoContrast: true,
  fontFamily: "Rubik, system-ui, sans-serif",
  headings: { fontFamily: "Rubik, system-ui, sans-serif", fontWeight: "600" },
  defaultRadius: "md",
  radius: { md: "12px", lg: "20px" },
});

/** Semantic tokens, light and dark, from the approved mocks. */
export const tokens = {
  light: {
    bg: "#F4F5F8",
    card: "#FFFFFF",
    text: "#101828",
    muted: "#5B6474",
    line: "#E4E7EC",
    soft: "#F2F4F7",
    accent: "#4F46E5",
    "on-accent": "#FFFFFF",
    "accent-soft": "#EEF0FF",
    "accent-text": "#3730A3",
    "nav-text": "#475467",
    link: "#4338CA",
    gain: "#047857",
    "gain-soft": "#ECFDF3",
    loss: "#B42318",
    "loss-soft": "#FEF3F2",
    warn: "#B54708",
    "warn-soft": "#FFFAEB",
    badge: "#B54708",
    "on-badge": "#FFFFFF",
    scrim: "rgba(16, 24, 40, 0.45)",
    "flow-in": "#05603A",
    "flow-in-soft": "#ECFDF3",
    "flow-out": "#B93815",
    "flow-out-soft": "#FFF4ED",
    manual: "#5925DC",
    "manual-soft": "#F4F3FF",
    fixed: "#0E7090",
    "fixed-soft": "#ECFDFF",
    detail: "#FAFAFB",
    shadow: "rgba(16, 24, 40, 0.14)",
    // Charts and tables of figures. XIRR is the strong tone and TWR the soft fill outlined in
    // it, in both themes, so switching themes never swaps what a colour means.
    "chart-grid": "#EEF0F3",
    "chart-zero": "#D0D5DD",
    "chart-contrib": "#667085",
    "chart-hover": "#F7F8FA",
    xirr: "#4F46E5",
    "twr-fill": "#E0E7FF",
    inflation: "#B54708",
    none: "#667085",
    "row-head": "#FAFAFB",
    "sub-row": "#F8F9FC",
    "pos-cell": "rgb(16, 185, 129)",
    "pos-cell-text": "#065F46",
    "neg-cell": "rgb(240, 68, 56)",
    "neg-cell-text": "#912018",
    // Categories (accounts, securities, asset classes) in a fixed order; the last is "other".
    "series-1": "#4F46E5",
    "series-2": "#D97706",
    "series-3": "#0E9F6E",
    "series-4": "#E11D48",
    "series-5": "#0891B2",
    "series-6": "#9333EA",
    "series-7": "#65A30D",
    "series-8": "#94A3B8",
  },
  dark: {
    bg: "#0E1015",
    card: "#161922",
    text: "#F2F4F7",
    muted: "#A0A8B6",
    line: "#2A303C",
    soft: "#1F2430",
    accent: "#818CF8",
    "on-accent": "#0E1015",
    "accent-soft": "#262A4A",
    "accent-text": "#C7D2FE",
    "nav-text": "#B4BCC8",
    link: "#A5B4FC",
    gain: "#4ADE80",
    "gain-soft": "#12301F",
    loss: "#F97066",
    "loss-soft": "#3A1714",
    warn: "#FBBF24",
    "warn-soft": "#33280F",
    badge: "#FBBF24",
    "on-badge": "#1F1300",
    scrim: "rgba(0, 0, 0, 0.6)",
    "flow-in": "#86EFAC",
    "flow-in-soft": "#12301F",
    "flow-out": "#FDBA74",
    "flow-out-soft": "#332012",
    manual: "#D8B4FE",
    "manual-soft": "#2E2140",
    fixed: "#67E8F9",
    "fixed-soft": "#0F2A33",
    detail: "#1A1E27",
    shadow: "rgba(0, 0, 0, 0.5)",
    "chart-grid": "#222733",
    "chart-zero": "#3A4150",
    "chart-contrib": "#8A93A3",
    "chart-hover": "#1C2029",
    xirr: "#A5B4FC",
    "twr-fill": "#2A2F5C",
    inflation: "#FBBF24",
    none: "#8A93A3",
    "row-head": "#1A1E27",
    "sub-row": "#13161D",
    "pos-cell": "rgb(52, 211, 153)",
    "pos-cell-text": "#A7F3D0",
    "neg-cell": "rgb(249, 112, 102)",
    "neg-cell-text": "#FECACA",
    "series-1": "#818CF8",
    "series-2": "#FBBF24",
    "series-3": "#34D399",
    "series-4": "#FB7185",
    "series-5": "#22D3EE",
    "series-6": "#C084FC",
    "series-7": "#A3E635",
    "series-8": "#94A3B8",
  },
} as const;

export type TokenName = keyof (typeof tokens)["light"];

/** `var(--tik-name)`, for style props. */
export function token(name: TokenName): string {
  return `var(--tik-${name})`;
}

function prefixed(values: Record<string, string>): Record<string, string> {
  return Object.fromEntries(Object.entries(values).map(([k, v]) => [`--tik-${k}`, v]));
}

export const cssVariablesResolver: CSSVariablesResolver = () => ({
  variables: {},
  light: {
    ...prefixed(tokens.light),
    "--mantine-color-body": tokens.light.bg,
    "--mantine-color-text": tokens.light.text,
  },
  dark: {
    ...prefixed(tokens.dark),
    "--mantine-color-body": tokens.dark.bg,
    "--mantine-color-text": tokens.dark.text,
  },
});

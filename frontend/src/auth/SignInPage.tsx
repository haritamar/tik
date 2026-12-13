import { Alert, Box, Button, Stack, Text, Title } from "@mantine/core";
import { useTranslation } from "react-i18next";

import { LanguageToggle } from "../shell/controls";
import { token } from "../theme/theme";
import { useProviderWording } from "./provider";

const ERRORS = ["not_invited", "account_mismatch", "email_not_verified", "sign_in_failed"] as const;

/** Where to come back to after signing in: the page the user was on (never the sign-in page). */
export function returnTarget(location: Pick<Location, "pathname" | "search" | "hash">): string {
  if (location.hash.startsWith("#/signin")) return "/";
  return `${location.pathname}${location.search}${location.hash}`;
}

/** The server's answer to an invited person who may not sign in until an admin approves. */
const WAITING = "waiting_approval";

/** The error code the server put in the address, as one we have words for. */
function errorOf(search: string): (typeof ERRORS)[number] | null {
  const code = new URLSearchParams(search).get("error");
  if (code === null || code === WAITING) return null;
  return (ERRORS as readonly string[]).includes(code)
    ? (code as (typeof ERRORS)[number])
    : "sign_in_failed";
}

/** Shown instead of the app whenever nobody is signed in (hosted). One button, to the provider. */
export function SignInPage() {
  const { t } = useTranslation();
  const provider = useProviderWording();
  const error = errorOf(window.location.search);
  // Not an error: they are invited. Checking again is signing in again.
  const waiting = new URLSearchParams(window.location.search).get("error") === WAITING;
  const href = `/api/auth/login?next=${encodeURIComponent(returnTarget(window.location))}`;
  return (
    <Box
      component="main"
      mih="100vh"
      style={{ display: "flex", alignItems: "center", justifyContent: "center", padding: 16 }}
    >
      <Stack
        gap={20}
        maw={440}
        w="100%"
        p={28}
        style={{
          background: token("card"),
          border: `1px solid ${token("line")}`,
          borderRadius: 16,
        }}
      >
        <Box style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
          <Box style={{ display: "flex", alignItems: "center", gap: 10 }}>
            <img
              src="/favicon.svg"
              alt=""
              width={36}
              height={36}
              style={{ display: "block", borderRadius: 8 }}
            />
            <Text fw={700} fz={22}>
              {t("app.name")}
            </Text>
          </Box>
          <LanguageToggle />
        </Box>
        <Title order={1} fz={24}>
          {t(waiting ? "signin.waiting.title" : "signin.title")}
        </Title>
        <Text c={token(waiting ? "text" : "muted")}>
          {t(waiting ? "signin.waiting.body" : "signin.intro", provider)}
        </Text>
        {error !== null && (
          <Alert color="red" role="alert" title={t("signin.errorTitle")}>
            {t(`signin.errors.${error}`, provider)}
          </Alert>
        )}
        <Button component="a" href={href} size="md" radius={12}>
          {t(waiting ? "signin.waiting.check" : "signin.button", provider)}
        </Button>
        <Text fz={14}>
          <a href="/#/privacy" style={{ color: token("accent-text") }}>
            {t("signin.privacy")}
          </a>
        </Text>
      </Stack>
    </Box>
  );
}

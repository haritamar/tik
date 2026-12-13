import { Anchor, Box, Button, Stack, Text, Title } from "@mantine/core";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";

import { useSecurityName } from "../../analytics/securityNames";
import { api, unwrap } from "../../api/client";
import { forPortfolio, portfolioKey } from "../../api/keys";
import { useNotAdmin } from "../../auth/useMe";
import { token } from "../../theme/theme";
import { type FundFeeQuestion, useFundFeeQuestions, usePortfolioScope } from "./dataApi";
import { NoteText, SecurityLink } from "./Notice";
import { errorCode, Note } from "./ui";

// Fund fees: the funds the portfolio holds that no source gives a yearly fee for, in one card (a row
// each: the name, the way to enter the fee, the lookup links: TASE or Maya for a number TASE
// lists, Yahoo for a foreign security with a ticker, old#573). The answer is a manual entry in the
// security's drawer (a manager's). The links are for the user to open: none is fetched. Not an open question: nothing waits on it, so it isn't in Data's count.
// The ticker question can also be answered "it has no Yahoo ticker" (the administrator's, since
// securities are shared, old#565); the drawer undoes it.

/** Answer that the security has no Yahoo ticker; the list is fetched again without it. */
function NoTickerButton({ securityId }: { securityId: number }) {
  const { t } = useTranslation();
  const { portfolioId } = usePortfolioScope();
  const client = useQueryClient();
  const answer = useMutation({
    mutationFn: async () =>
      unwrap(
        await api.PATCH("/api/securities/{security_id}", {
          params: { ...forPortfolio(portfolioId).params, path: { security_id: securityId } },
          body: { no_ticker: true },
        }),
      ),
    onSuccess: () => {
      void client.invalidateQueries({ queryKey: portfolioKey(portfolioId) });
    },
  });
  return (
    <>
      <Button
        variant="subtle"
        size="compact-md"
        fz={15}
        fw={400}
        px={0}
        c={token("accent-text")}
        loading={answer.isPending}
        onClick={() => {
          answer.mutate();
        }}
      >
        {t("data.funds.noTicker")}
      </Button>
      {answer.isError && (
        <Note tone="loss" role="alert">
          {t(`data.errors.${errorCode(answer.error)}`, {
            defaultValue: t("data.errors.unknown"),
          })}
        </Note>
      )}
    </>
  );
}

function Question({ q, canAnswer }: { q: FundFeeQuestion; canAnswer: boolean }) {
  const { t } = useTranslation();
  const name = useSecurityName()(q.security_id, q.name);
  return (
    <Box
      component="li"
      aria-label={name}
      style={{
        minWidth: 0,
        listStyle: "none",
        padding: "12px 0",
        borderTop: `1px solid ${token("line")}`,
        display: "flex",
        flexWrap: "wrap",
        alignItems: "baseline",
        gap: "6px 16px",
      }}
    >
      <Text fz={15} lh={1.5} style={{ flex: "1 1 14rem", minWidth: 0, overflowWrap: "anywhere" }}>
        <NoteText note={q.note} />
      </Text>
      <Box style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "6px 16px" }}>
        <Text fz={15}>
          <SecurityLink id={q.security_id} title={name}>
            {q.ask_ticker ? t("data.funds.setTicker") : t("data.funds.enter")}
          </SecurityLink>
        </Text>
        {q.ask_ticker && canAnswer && <NoTickerButton securityId={q.security_id} />}
        {q.tase_url && q.tase_number && (
          <Anchor
            href={q.tase_url}
            target="_blank"
            rel="noopener noreferrer"
            fz={15}
            c={token("accent-text")}
          >
            {t("data.funds.lookupTase", { number: q.tase_number })}
          </Anchor>
        )}
        {q.maya_url && q.tase_number && (
          <Anchor
            href={q.maya_url}
            target="_blank"
            rel="noopener noreferrer"
            fz={15}
            c={token("accent-text")}
          >
            {t("data.funds.lookupMaya", { number: q.tase_number })}
          </Anchor>
        )}
        {q.yahoo_url && q.yahoo_ticker && (
          <Anchor
            href={q.yahoo_url}
            target="_blank"
            rel="noopener noreferrer"
            fz={15}
            c={token("accent-text")}
          >
            {t("data.funds.lookupYahoo", { ticker: q.yahoo_ticker })}
          </Anchor>
        )}
      </Box>
    </Box>
  );
}

export function FundFeesSection() {
  const { t } = useTranslation();
  const { canManage } = usePortfolioScope();
  const notAdmin = useNotAdmin();
  const questions = useFundFeeQuestions();
  // A failed or empty list says nothing: this is an extra, not something to alarm.
  const list = questions.data ?? [];
  if (!canManage || list.length === 0) return null;
  const tickers = list.filter((q) => q.ask_ticker).length;
  const fees = list.length - tickers;
  return (
    <Box component="section" data-fb="fund-fees" aria-labelledby="fund-fees-title">
      <Stack gap={12}>
        <Title id="fund-fees-title" order={2} fz={19} fw={600}>
          {t("data.funds.sectionTitle")}
        </Title>
        <Box
          component="article"
          style={{
            minWidth: 0,
            background: token("card"),
            borderRadius: 20,
            padding: "18px 20px",
            border: `1px solid ${token("line")}`,
          }}
        >
          {fees > 0 && (
            <Text fz={14} c={token("muted")} lh={1.5} mb={8}>
              {t("data.funds.why", { count: fees })}
            </Text>
          )}
          {tickers > 0 && (
            <Text fz={14} c={token("muted")} lh={1.5} mb={8}>
              {t("data.funds.whyTicker", { count: tickers })}
            </Text>
          )}
          <Box component="ul" style={{ margin: 0, padding: 0 }}>
            {list.map((q) => (
              <Question key={q.security_id} q={q} canAnswer={!notAdmin} />
            ))}
          </Box>
        </Box>
      </Stack>
    </Box>
  );
}

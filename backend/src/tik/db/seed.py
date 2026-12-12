"""Seed action mappings: every action listed in docs/plan/05-parsers/.

`sync_seed_mappings` is idempotent. It makes the is_seed rows match SEED_MAPPINGS exactly and
never touches user-added mappings (is_seed=False).
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import Institution, MappingCondition, TransactionType
from tik.db.models import ActionMapping
from tik.text import normalize_text

Inst = Institution
TT = TransactionType
Cond = MappingCondition


@dataclass(frozen=True)
class SeedMapping:
    institution: Institution
    raw_action: str
    normalized_type: TransactionType
    condition: MappingCondition = MappingCondition.ANY
    description_regex: str = ""
    priority: int = 0

    @property
    def key(self) -> tuple[Institution, str, str, MappingCondition]:
        return (
            self.institution,
            normalize_text(self.raw_action),
            self.description_regex,
            self.condition,
        )


SEED_MAPPINGS: tuple[SeedMapping, ...] = (
    # Otsar Ha-Hayal
    SeedMapping(Inst.OTSAR, "קניה בבורסה", TT.BUY),
    SeedMapping(Inst.OTSAR, "קניה מחוץ לבורסה", TT.BUY),
    SeedMapping(Inst.OTSAR, "מכירה מחוץ לבורסה", TT.SELL),
    SeedMapping(Inst.OTSAR, "העברה חיצונית מח-ן", TT.SECURITY_TRANSFER_OUT, Cond.HAS_SECURITY),
    SeedMapping(Inst.OTSAR, "העברה חיצונית מח-ן", TT.FEE_OTHER, Cond.NO_SECURITY),
    SeedMapping(Inst.OTSAR, "דמי נהול פקדון ניע", TT.FEE_CUSTODY),
    # Decided with the maintainer, 05/12/2026 (issue old#284): see 05-parsers/01-otsar-...
    SeedMapping(Inst.OTSAR, "מכירה בבורסה", TT.SELL),
    SeedMapping(Inst.OTSAR, "פידיון", TT.SELL),  # a redemption: units out, money in
    SeedMapping(Inst.OTSAR, "דיבידנד", TT.DIVIDEND),
    SeedMapping(Inst.OTSAR, "ריבית", TT.INTEREST),
    SeedMapping(Inst.OTSAR, 'החזר מס חו"ל', TT.TAX_REFUND),  # a row of amount 0 is no flow
    SeedMapping(Inst.OTSAR, "תיקון מס ר", TT.TAX_REFUND, Cond.AMOUNT_POSITIVE),
    SeedMapping(Inst.OTSAR, "תיקון מס ר", TT.TAX, Cond.AMOUNT_NEGATIVE),
    # A security exchange: units of one security number out, another's in, no money (a giver's
    # amount is its fees). Never a flow. Its cancellation is dropped by the parser.
    SeedMapping(Inst.OTSAR, "אחוד/פצול הון נותן", TT.INTERNAL_TRANSFER),
    SeedMapping(Inst.OTSAR, "אחוד/פצול הון מקבל", TT.INTERNAL_TRANSFER),
    # Excellence
    SeedMapping(Inst.EXCELLENCE, "ק/רצף", TT.BUY),
    SeedMapping(Inst.EXCELLENCE, "העברה", TT.CASH_DEPOSIT, Cond.NO_SECURITY),
    SeedMapping(Inst.EXCELLENCE, "ריבית", TT.INTEREST),
    # Foreign purchases (see the cycle described in importers/excellence.py)
    SeedMapping(Inst.EXCELLENCE, "ק/חול", TT.BUY),
    SeedMapping(Inst.EXCELLENCE, "מ/חול", TT.SELL),
    SeedMapping(Inst.EXCELLENCE, "קניה", TT.FX_CONVERSION, Cond.NO_SECURITY),
    SeedMapping(Inst.EXCELLENCE, "מש/המר", TT.FX_CONVERSION, Cond.NO_SECURITY),
    SeedMapping(Inst.EXCELLENCE, "הפ/המר", TT.FX_CONVERSION, Cond.NO_SECURITY),
    SeedMapping(Inst.EXCELLENCE, "מש/עמל", TT.FEE_OTHER, Cond.NO_SECURITY),
    SeedMapping(Inst.EXCELLENCE, "מש/ריב", TT.FEE_OTHER, Cond.NO_SECURITY),  # debit interest
    # Spark
    SeedMapping(Inst.SPARK, "קניה רצף", TT.BUY),
    SeedMapping(Inst.SPARK, "העברה מזומן בשח", TT.CASH_DEPOSIT, Cond.AMOUNT_POSITIVE),
    SeedMapping(Inst.SPARK, "העברה מזומן בשח", TT.CASH_WITHDRAWAL, Cond.AMOUNT_NEGATIVE),
    # A management fee is sometimes booked as an outgoing transfer: never a withdrawal.
    SeedMapping(Inst.SPARK, "העברה מזומן בשח", TT.FEE_MGMT, Cond.AMOUNT_NEGATIVE, "דמי ניהול"),
    SeedMapping(Inst.SPARK, "דמי טפול מזומן בשח", TT.FEE_ACCOUNT),
    SeedMapping(Inst.SPARK, "דמי ניהול מזומן בשח", TT.FEE_MGMT),
    SeedMapping(Inst.SPARK, "שונות מזומן בשח", TT.FEE_MGMT, description_regex="דמי ניהול"),
    # A promotion credited and taken back (a pair that cancels): a fee and its refund.
    SeedMapping(Inst.SPARK, "שונות מזומן בשח", TT.FEE_OTHER, description_regex="מבצע"),
    SeedMapping(Inst.SPARK, "ריבית בניע", TT.INTEREST),
    # Units bought with cash under a promotion: cash out, units in, like any buy.
    SeedMapping(Inst.SPARK, "הטבה", TT.BUY, Cond.HAS_SECURITY),
    # Kraken: raw_action is the ledger `type`, raw_description its `subtype`. spend + receive
    # are paired by refid into one CRYPTO_BUY. Only cash deposits (USD.HOLD) are seeded; a crypto
    # deposit would be a transfer in. Only earn/reward is income: earn/autoallocation moves funds
    # into staking: an INTERNAL_TRANSFER between the account's own wallets (see
    # docs/plan/05-parsers/14-kraken-ledgers.md).
    SeedMapping(Inst.KRAKEN, "deposit", TT.CASH_DEPOSIT, Cond.NO_SECURITY),
    SeedMapping(Inst.KRAKEN, "spend", TT.CRYPTO_BUY),
    SeedMapping(Inst.KRAKEN, "receive", TT.CRYPTO_BUY),
    SeedMapping(Inst.KRAKEN, "earn", TT.STAKING_REWARD, description_regex="^reward$"),
    SeedMapping(Inst.KRAKEN, "earn", TT.INTERNAL_TRANSFER, description_regex="^autoallocation$"),
    # Phoenix pension funds (importers/phoenix.py): the reports' movement labels. A transfer to
    # or from another fund is money crossing the boundary, like a deposit or a withdrawal;
    # insurance is money leaving to pay for cover; gains and the actuarial adjustment are the
    # fund's return.
    SeedMapping(Inst.PHOENIX, "הפקדות כספים לחשבון", TT.CASH_DEPOSIT),
    SeedMapping(Inst.PHOENIX, "כספים שהופקדו לקרן", TT.CASH_DEPOSIT),
    SeedMapping(Inst.PHOENIX, "כספים שהעברת לחשבון", TT.CASH_DEPOSIT),
    SeedMapping(Inst.PHOENIX, "כספים שהעברת לפוליסה", TT.CASH_DEPOSIT),
    SeedMapping(Inst.PHOENIX, "כספים שהעברת מהחשבון", TT.CASH_WITHDRAWAL),
    SeedMapping(Inst.PHOENIX, "כספים שמשכת מהחשבון", TT.CASH_WITHDRAWAL),
    SeedMapping(Inst.PHOENIX, "רווחים בניכוי הוצאות ניהול השקעות", TT.FUND_RETURN),
    SeedMapping(Inst.PHOENIX, "רווחים/הפסדים בניכוי הוצאות ניהול השקעות", TT.FUND_RETURN),
    SeedMapping(Inst.PHOENIX, "הפסדים בניכוי הוצאות ניהול השקעות", TT.FUND_RETURN),
    SeedMapping(Inst.PHOENIX, "עדכון יתרת הכספים בגין הפעלת מנגנון איזון אקטוארי", TT.FUND_RETURN),
    SeedMapping(Inst.PHOENIX, "דמי ניהול שנגבו בשנה זו", TT.FEE_MGMT),
    SeedMapping(Inst.PHOENIX, "עלות הביטוח לסיכוני נכות", TT.INSURANCE),
    SeedMapping(Inst.PHOENIX, "עלות הביטוח לשאירים", TT.INSURANCE),
    SeedMapping(Inst.PHOENIX, "עלות הביטוח למקרה מוות", TT.INSURANCE),
    # The quarterly report's wording.
    SeedMapping(Inst.PHOENIX, "עלות ביטוח לסיכוני נכות", TT.INSURANCE),
    SeedMapping(Inst.PHOENIX, "עלות ביטוח לשאירים", TT.INSURANCE),
    SeedMapping(Inst.PHOENIX, "עלות ביטוח למקרה מוות", TT.INSURANCE),
    # Phoenix managers' insurance policies (importers/phoenix_policy.py): the yearly report's own
    # labels (the rest are the pension reports'). A cover's cost keeps its first printed line.
    SeedMapping(Inst.PHOENIX, "הפקדות כספים לפוליסה", TT.CASH_DEPOSIT),
    SeedMapping(Inst.PHOENIX, "כספים שהעברת מהפוליסה", TT.CASH_WITHDRAWAL),
    SeedMapping(Inst.PHOENIX, "כספים שמשכת מהפוליסה", TT.CASH_WITHDRAWAL),
    SeedMapping(Inst.PHOENIX, "עלות הביטוח למקרה", TT.INSURANCE),
    # A later report restating where the year started (an overpaid deposit refunded, say): tik
    # books the difference from the previous report's closing as money in or out
    # (ingest/staging.py), as the next yearly report's adjustments row will.
    SeedMapping(
        Inst.PHOENIX, "התאמות ליתרת סגירה לשנה קודמת", TT.CASH_DEPOSIT, Cond.AMOUNT_POSITIVE
    ),
    SeedMapping(
        Inst.PHOENIX, "התאמות ליתרת סגירה לשנה קודמת", TT.CASH_WITHDRAWAL, Cond.AMOUNT_NEGATIVE
    ),
    # Clal pension funds (importers/clal.py): the same kinds of rows as Phoenix's, in the
    # spellings the Clal reports use. The fee refund is a negative management fee.
    SeedMapping(Inst.CLAL, "הפקדות כספים לחשבון", TT.CASH_DEPOSIT),
    SeedMapping(Inst.CLAL, "כספים שהופקדו לקרן", TT.CASH_DEPOSIT),
    SeedMapping(Inst.CLAL, "כספים שהעברת לחשבון", TT.CASH_DEPOSIT),
    SeedMapping(Inst.CLAL, "כספים שהעברת מהחשבון", TT.CASH_WITHDRAWAL),
    SeedMapping(Inst.CLAL, "כספים שמשכת מהחשבון", TT.CASH_WITHDRAWAL),
    SeedMapping(Inst.CLAL, "רווחים בניכוי הוצאות ניהול השקעות", TT.FUND_RETURN),
    SeedMapping(Inst.CLAL, "רווחים/הפסדים בניכוי הוצאות ניהול השקעות", TT.FUND_RETURN),
    SeedMapping(Inst.CLAL, "הפסדים בניכוי הוצאות ניהול השקעות", TT.FUND_RETURN),
    SeedMapping(Inst.CLAL, "עדכון יתרת הכספים בגין הפעלת מנגנון איזון אקטוארי", TT.FUND_RETURN),
    SeedMapping(Inst.CLAL, "דמי ניהול שנגבו בשנה זו", TT.FEE_MGMT),
    SeedMapping(Inst.CLAL, "דמי ניהול שנגבו בתקופת הדוח", TT.FEE_MGMT),
    SeedMapping(Inst.CLAL, 'החזר דמי ניהול בגין תשלום דמי סליקה ע"י המעסיק', TT.FEE_MGMT),
    SeedMapping(Inst.CLAL, "עלות הביטוח לסיכוני נכות", TT.INSURANCE),
    SeedMapping(Inst.CLAL, "עלות הביטוח לשארים", TT.INSURANCE),
    SeedMapping(Inst.CLAL, "עלות הביטוח למקרה מוות", TT.INSURANCE),
    SeedMapping(Inst.CLAL, "עלות ביטוח לסיכוני נכות", TT.INSURANCE),
    SeedMapping(Inst.CLAL, "עלות ביטוח לשארים", TT.INSURANCE),
    SeedMapping(Inst.CLAL, "עלות ביטוח למקרה מוות", TT.INSURANCE),
    SeedMapping(Inst.CLAL, "התאמות ליתרת סגירה לשנה קודמת", TT.CASH_DEPOSIT, Cond.AMOUNT_POSITIVE),
    SeedMapping(
        Inst.CLAL, "התאמות ליתרת סגירה לשנה קודמת", TT.CASH_WITHDRAWAL, Cond.AMOUNT_NEGATIVE
    ),
    # Clal managers' insurance policies (importers/clal_policy.py): the yearly report's labels.
    # The insurance cost rows are the covers' first printed line (the label wraps).
    SeedMapping(Inst.CLAL, "הפקדות כספים לפוליסה", TT.CASH_DEPOSIT),
    SeedMapping(Inst.CLAL, "כספים שהעברת לפוליסה", TT.CASH_DEPOSIT),
    SeedMapping(Inst.CLAL, "כספים שהעברת מהפוליסה", TT.CASH_WITHDRAWAL),
    SeedMapping(Inst.CLAL, "דמי ניהול שניגבו בשנה זו", TT.FEE_MGMT),
    SeedMapping(Inst.CLAL, "עלות פיצוי חודשי באובדן", TT.INSURANCE),
    SeedMapping(Inst.CLAL, "עלות שחרור מפרמיה באובדן", TT.INSURANCE),
    # Interactive Brokers: the parser names trades by side and conversions itself; cash rows
    # keep the Flex report's own type (importers/ibkr.py).
    SeedMapping(Inst.IBKR, "BUY", TT.BUY, Cond.HAS_SECURITY),
    SeedMapping(Inst.IBKR, "SELL", TT.SELL, Cond.HAS_SECURITY),
    SeedMapping(Inst.IBKR, "currency conversion", TT.FX_CONVERSION, Cond.NO_SECURITY),
    SeedMapping(Inst.IBKR, "Deposits/Withdrawals", TT.CASH_DEPOSIT, Cond.AMOUNT_POSITIVE),
    SeedMapping(Inst.IBKR, "Deposits/Withdrawals", TT.CASH_WITHDRAWAL, Cond.AMOUNT_NEGATIVE),
    # By type only: the description names the month. Interest paid is a cost (decided with the
    # maintainer, 08/12/2026); a row with the other sign (a correction) is asked.
    SeedMapping(Inst.IBKR, "Broker Interest Paid", TT.FEE_OTHER, Cond.AMOUNT_NEGATIVE),
    SeedMapping(Inst.IBKR, "Broker Interest Received", TT.INTEREST, Cond.AMOUNT_POSITIVE),
)


@dataclass(frozen=True)
class SeedResult:
    added: int
    updated: int
    removed: int


def sync_seed_mappings(session: Session) -> SeedResult:
    wanted = {m.key: m for m in SEED_MAPPINGS}
    # Only the seed rows: a portfolio's own rows (which may override a seed's key) are theirs.
    rows = session.scalars(select(ActionMapping).where(ActionMapping.portfolio_id.is_(None))).all()
    seen: set[tuple[Institution, str, str, MappingCondition]] = set()
    added = updated = removed = 0
    for row in (r for r in rows if r.is_seed):
        key = (row.institution, row.raw_action, row.description_regex, row.condition)
        seed = wanted.get(key)
        if seed is None or key in seen:  # stale, or a duplicate
            session.delete(row)
            removed += 1
            continue
        seen.add(key)
        if (row.normalized_type, row.priority) != (seed.normalized_type, seed.priority):
            row.normalized_type = seed.normalized_type
            row.priority = seed.priority
            updated += 1
    for key, seed in wanted.items():
        if key not in seen:
            session.add(
                ActionMapping(
                    institution=seed.institution,
                    raw_action=key[1],
                    description_regex=seed.description_regex,
                    condition=seed.condition,
                    normalized_type=seed.normalized_type,
                    priority=seed.priority,
                    is_seed=True,
                )
            )
            added += 1
    session.flush()
    return SeedResult(added=added, updated=updated, removed=removed)

import re
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tik.db.enums import Institution, MappingCondition, TransactionType
from tik.db.models import ActionMapping, Portfolio
from tik.db.seed import SEED_MAPPINGS, sync_seed_mappings
from tik.text import normalize_text

pytestmark = pytest.mark.postgres  # the seed sync and its constraints

PARSERS = Path(__file__).resolve().parents[2] / "docs" / "plan" / "05-parsers"


def parsers_section() -> str:
    """The plan's Parsers section: its files in order, as one text."""
    return "\n".join(f.read_text(encoding="utf-8") for f in sorted(PARSERS.glob("*.md")))


# The plan's Parsers section, as an explicit table. Changing a seed means changing this table and
# the plan together.
EXPECTED = {
    (Institution.OTSAR, "קניה בבורסה", MappingCondition.ANY, ""): TransactionType.BUY,
    (Institution.OTSAR, "קניה מחוץ לבורסה", MappingCondition.ANY, ""): TransactionType.BUY,
    (Institution.OTSAR, "מכירה מחוץ לבורסה", MappingCondition.ANY, ""): TransactionType.SELL,
    (
        Institution.OTSAR,
        "העברה חיצונית מח-ן",
        MappingCondition.HAS_SECURITY,
        "",
    ): TransactionType.SECURITY_TRANSFER_OUT,
    (
        Institution.OTSAR,
        "העברה חיצונית מח-ן",
        MappingCondition.NO_SECURITY,
        "",
    ): TransactionType.FEE_OTHER,
    (
        Institution.OTSAR,
        "דמי נהול פקדון ניע",
        MappingCondition.ANY,
        "",
    ): TransactionType.FEE_CUSTODY,
    (Institution.OTSAR, "מכירה בבורסה", MappingCondition.ANY, ""): TransactionType.SELL,
    (Institution.OTSAR, "פידיון", MappingCondition.ANY, ""): TransactionType.SELL,
    (Institution.OTSAR, "דיבידנד", MappingCondition.ANY, ""): TransactionType.DIVIDEND,
    (Institution.OTSAR, "ריבית", MappingCondition.ANY, ""): TransactionType.INTEREST,
    (Institution.OTSAR, 'החזר מס חו"ל', MappingCondition.ANY, ""): TransactionType.TAX_REFUND,
    (
        Institution.OTSAR,
        "תיקון מס ר",
        MappingCondition.AMOUNT_POSITIVE,
        "",
    ): TransactionType.TAX_REFUND,
    (
        Institution.OTSAR,
        "תיקון מס ר",
        MappingCondition.AMOUNT_NEGATIVE,
        "",
    ): TransactionType.TAX,
    (
        Institution.OTSAR,
        "אחוד/פצול הון נותן",
        MappingCondition.ANY,
        "",
    ): TransactionType.INTERNAL_TRANSFER,
    (
        Institution.OTSAR,
        "אחוד/פצול הון מקבל",
        MappingCondition.ANY,
        "",
    ): TransactionType.INTERNAL_TRANSFER,
    (Institution.EXCELLENCE, "ק/רצף", MappingCondition.ANY, ""): TransactionType.BUY,
    (
        Institution.EXCELLENCE,
        "העברה",
        MappingCondition.NO_SECURITY,
        "",
    ): TransactionType.CASH_DEPOSIT,
    (Institution.EXCELLENCE, "ריבית", MappingCondition.ANY, ""): TransactionType.INTEREST,
    (Institution.EXCELLENCE, "ק/חול", MappingCondition.ANY, ""): TransactionType.BUY,
    (Institution.EXCELLENCE, "מ/חול", MappingCondition.ANY, ""): TransactionType.SELL,
    (
        Institution.EXCELLENCE,
        "מש/המר",
        MappingCondition.NO_SECURITY,
        "",
    ): TransactionType.FX_CONVERSION,
    (
        Institution.EXCELLENCE,
        "הפ/המר",
        MappingCondition.NO_SECURITY,
        "",
    ): TransactionType.FX_CONVERSION,
    (
        Institution.EXCELLENCE,
        "מש/ריב",
        MappingCondition.NO_SECURITY,
        "",
    ): TransactionType.FEE_OTHER,
    (
        Institution.EXCELLENCE,
        "קניה",
        MappingCondition.NO_SECURITY,
        "",
    ): TransactionType.FX_CONVERSION,
    (
        Institution.EXCELLENCE,
        "מש/עמל",
        MappingCondition.NO_SECURITY,
        "",
    ): TransactionType.FEE_OTHER,
    (Institution.SPARK, "קניה רצף", MappingCondition.ANY, ""): TransactionType.BUY,
    (
        Institution.SPARK,
        "העברה מזומן בשח",
        MappingCondition.AMOUNT_POSITIVE,
        "",
    ): TransactionType.CASH_DEPOSIT,
    (
        Institution.SPARK,
        "העברה מזומן בשח",
        MappingCondition.AMOUNT_NEGATIVE,
        "",
    ): TransactionType.CASH_WITHDRAWAL,
    (
        Institution.SPARK,
        "העברה מזומן בשח",
        MappingCondition.AMOUNT_NEGATIVE,
        "דמי ניהול",
    ): TransactionType.FEE_MGMT,
    (
        Institution.SPARK,
        "דמי טפול מזומן בשח",
        MappingCondition.ANY,
        "",
    ): TransactionType.FEE_ACCOUNT,
    (Institution.SPARK, "דמי ניהול מזומן בשח", MappingCondition.ANY, ""): TransactionType.FEE_MGMT,
    (
        Institution.SPARK,
        "שונות מזומן בשח",
        MappingCondition.ANY,
        "דמי ניהול",
    ): TransactionType.FEE_MGMT,
    (Institution.SPARK, "שונות מזומן בשח", MappingCondition.ANY, "מבצע"): TransactionType.FEE_OTHER,
    (Institution.SPARK, "ריבית בניע", MappingCondition.ANY, ""): TransactionType.INTEREST,
    (Institution.SPARK, "הטבה", MappingCondition.HAS_SECURITY, ""): TransactionType.BUY,
    (
        Institution.KRAKEN,
        "deposit",
        MappingCondition.NO_SECURITY,
        "",
    ): TransactionType.CASH_DEPOSIT,
    (Institution.KRAKEN, "spend", MappingCondition.ANY, ""): TransactionType.CRYPTO_BUY,
    (Institution.KRAKEN, "receive", MappingCondition.ANY, ""): TransactionType.CRYPTO_BUY,
    (Institution.KRAKEN, "earn", MappingCondition.ANY, "^reward$"): TransactionType.STAKING_REWARD,
    (
        Institution.KRAKEN,
        "earn",
        MappingCondition.ANY,
        "^autoallocation$",
    ): TransactionType.INTERNAL_TRANSFER,
    (
        Institution.PHOENIX,
        "הפקדות כספים לחשבון",
        MappingCondition.ANY,
        "",
    ): TransactionType.CASH_DEPOSIT,
    (
        Institution.PHOENIX,
        "כספים שהופקדו לקרן",
        MappingCondition.ANY,
        "",
    ): TransactionType.CASH_DEPOSIT,
    (
        Institution.PHOENIX,
        "כספים שהעברת לחשבון",
        MappingCondition.ANY,
        "",
    ): TransactionType.CASH_DEPOSIT,
    (
        Institution.PHOENIX,
        "כספים שהעברת לפוליסה",
        MappingCondition.ANY,
        "",
    ): TransactionType.CASH_DEPOSIT,
    (
        Institution.PHOENIX,
        "כספים שהעברת מהחשבון",
        MappingCondition.ANY,
        "",
    ): TransactionType.CASH_WITHDRAWAL,
    (
        Institution.PHOENIX,
        "כספים שמשכת מהחשבון",
        MappingCondition.ANY,
        "",
    ): TransactionType.CASH_WITHDRAWAL,
    (
        Institution.PHOENIX,
        "רווחים בניכוי הוצאות ניהול השקעות",
        MappingCondition.ANY,
        "",
    ): TransactionType.FUND_RETURN,
    (
        Institution.PHOENIX,
        "רווחים/הפסדים בניכוי הוצאות ניהול השקעות",
        MappingCondition.ANY,
        "",
    ): TransactionType.FUND_RETURN,
    (
        Institution.PHOENIX,
        "עדכון יתרת הכספים בגין הפעלת מנגנון איזון אקטוארי",
        MappingCondition.ANY,
        "",
    ): TransactionType.FUND_RETURN,
    (
        Institution.PHOENIX,
        "דמי ניהול שנגבו בשנה זו",
        MappingCondition.ANY,
        "",
    ): TransactionType.FEE_MGMT,
    (
        Institution.PHOENIX,
        "הפסדים בניכוי הוצאות ניהול השקעות",
        MappingCondition.ANY,
        "",
    ): TransactionType.FUND_RETURN,
    (
        Institution.PHOENIX,
        "עלות הביטוח לסיכוני נכות",
        MappingCondition.ANY,
        "",
    ): TransactionType.INSURANCE,
    (
        Institution.PHOENIX,
        "עלות ביטוח לסיכוני נכות",
        MappingCondition.ANY,
        "",
    ): TransactionType.INSURANCE,
    (
        Institution.PHOENIX,
        "עלות ביטוח לשאירים",
        MappingCondition.ANY,
        "",
    ): TransactionType.INSURANCE,
    (
        Institution.PHOENIX,
        "עלות ביטוח למקרה מוות",
        MappingCondition.ANY,
        "",
    ): TransactionType.INSURANCE,
    (
        Institution.PHOENIX,
        "התאמות ליתרת סגירה לשנה קודמת",
        MappingCondition.AMOUNT_POSITIVE,
        "",
    ): TransactionType.CASH_DEPOSIT,
    (
        Institution.PHOENIX,
        "התאמות ליתרת סגירה לשנה קודמת",
        MappingCondition.AMOUNT_NEGATIVE,
        "",
    ): TransactionType.CASH_WITHDRAWAL,
    (
        Institution.PHOENIX,
        "עלות הביטוח לשאירים",
        MappingCondition.ANY,
        "",
    ): TransactionType.INSURANCE,
    (
        Institution.PHOENIX,
        "עלות הביטוח למקרה מוות",
        MappingCondition.ANY,
        "",
    ): TransactionType.INSURANCE,
    (Institution.IBKR, "BUY", MappingCondition.HAS_SECURITY, ""): TransactionType.BUY,
    (Institution.IBKR, "SELL", MappingCondition.HAS_SECURITY, ""): TransactionType.SELL,
    (
        Institution.IBKR,
        "currency conversion",
        MappingCondition.NO_SECURITY,
        "",
    ): TransactionType.FX_CONVERSION,
    (
        Institution.IBKR,
        "Deposits/Withdrawals",
        MappingCondition.AMOUNT_POSITIVE,
        "",
    ): TransactionType.CASH_DEPOSIT,
    (
        Institution.IBKR,
        "Deposits/Withdrawals",
        MappingCondition.AMOUNT_NEGATIVE,
        "",
    ): TransactionType.CASH_WITHDRAWAL,
    (
        Institution.IBKR,
        "Broker Interest Paid",
        MappingCondition.AMOUNT_NEGATIVE,
        "",
    ): TransactionType.FEE_OTHER,
    (
        Institution.IBKR,
        "Broker Interest Received",
        MappingCondition.AMOUNT_POSITIVE,
        "",
    ): TransactionType.INTEREST,
}


# Clal's: the same kinds of rows as Phoenix's, in the spellings its reports use (plan: "Clal:
# pension funds").
_ANY = MappingCondition.ANY
EXPECTED.update(
    {
        (Institution.CLAL, label, _ANY, ""): ttype
        for label, ttype in {
            "הפקדות כספים לחשבון": TransactionType.CASH_DEPOSIT,
            "כספים שהופקדו לקרן": TransactionType.CASH_DEPOSIT,
            "כספים שהעברת לחשבון": TransactionType.CASH_DEPOSIT,
            "כספים שהעברת מהחשבון": TransactionType.CASH_WITHDRAWAL,
            "כספים שמשכת מהחשבון": TransactionType.CASH_WITHDRAWAL,
            "רווחים בניכוי הוצאות ניהול השקעות": TransactionType.FUND_RETURN,
            "רווחים/הפסדים בניכוי הוצאות ניהול השקעות": TransactionType.FUND_RETURN,
            "הפסדים בניכוי הוצאות ניהול השקעות": TransactionType.FUND_RETURN,
            "עדכון יתרת הכספים בגין הפעלת מנגנון איזון אקטוארי": TransactionType.FUND_RETURN,
            "דמי ניהול שנגבו בשנה זו": TransactionType.FEE_MGMT,
            "דמי ניהול שנגבו בתקופת הדוח": TransactionType.FEE_MGMT,
            'החזר דמי ניהול בגין תשלום דמי סליקה ע"י המעסיק': TransactionType.FEE_MGMT,
            "עלות הביטוח לסיכוני נכות": TransactionType.INSURANCE,
            "עלות הביטוח לשארים": TransactionType.INSURANCE,
            "עלות הביטוח למקרה מוות": TransactionType.INSURANCE,
            "עלות ביטוח לסיכוני נכות": TransactionType.INSURANCE,
            "עלות ביטוח לשארים": TransactionType.INSURANCE,
            "עלות ביטוח למקרה מוות": TransactionType.INSURANCE,
            # The managers' insurance policy's yearly report (plan: "Clal: managers' insurance
            # policy"); a cost row is its first printed line.
            "הפקדות כספים לפוליסה": TransactionType.CASH_DEPOSIT,
            "כספים שהעברת לפוליסה": TransactionType.CASH_DEPOSIT,
            "כספים שהעברת מהפוליסה": TransactionType.CASH_WITHDRAWAL,
            "דמי ניהול שניגבו בשנה זו": TransactionType.FEE_MGMT,
            "עלות פיצוי חודשי באובדן": TransactionType.INSURANCE,
            "עלות שחרור מפרמיה באובדן": TransactionType.INSURANCE,
        }.items()
    }
    | {
        # The Phoenix managers' insurance policy's yearly report (plan: "Phoenix: managers'
        # insurance policy"); its other labels are the pension reports'.
        (Institution.PHOENIX, label, MappingCondition.ANY, ""): kind
        for label, kind in {
            "הפקדות כספים לפוליסה": TransactionType.CASH_DEPOSIT,
            "כספים שהעברת מהפוליסה": TransactionType.CASH_WITHDRAWAL,
            "כספים שמשכת מהפוליסה": TransactionType.CASH_WITHDRAWAL,
            "עלות הביטוח למקרה": TransactionType.INSURANCE,
        }.items()
    }
    | {
        (
            Institution.CLAL,
            "התאמות ליתרת סגירה לשנה קודמת",
            MappingCondition.AMOUNT_POSITIVE,
            "",
        ): TransactionType.CASH_DEPOSIT,
        (
            Institution.CLAL,
            "התאמות ליתרת סגירה לשנה קודמת",
            MappingCondition.AMOUNT_NEGATIVE,
            "",
        ): TransactionType.CASH_WITHDRAWAL,
    }
)


def test_seed_matches_expected_table_exactly() -> None:
    actual = {
        (m.institution, m.raw_action, m.condition, m.description_regex): m.normalized_type
        for m in SEED_MAPPINGS
    }
    assert actual == EXPECTED


def test_expected_table_matches_plan_lines() -> None:
    """Each expected action appears in the plan on a line that names its type."""
    lines = parsers_section().replace("\\_", "_").splitlines()
    for (_, action, _, _), ttype in EXPECTED.items():
        assert any(f"`{action}`" in line and ttype.value in line for line in lines), action


def test_every_hebrew_action_in_plan_is_seeded() -> None:
    """Each backticked Hebrew action followed by an arrow in the Parsers section is seeded."""
    section = parsers_section()
    actions_lines = [line for line in section.splitlines() if "**Actions seen:**" in line]
    planned = set()
    for line in actions_lines:
        planned.update(re.findall(r"`([֐-׿][^`]*)`", line))
    seeded = {m.raw_action for m in SEED_MAPPINGS} | {
        m.description_regex for m in SEED_MAPPINGS if m.description_regex
    }
    not_actions = {"פחק בבנק"}  # the cash-sweep security's name, quoted in the same line
    assert planned, "parser section format changed"
    assert planned - not_actions <= seeded, planned - not_actions - seeded


def test_seed_strings_are_normalized() -> None:
    for m in SEED_MAPPINGS:
        assert normalize_text(m.raw_action) == m.raw_action


def test_seed_keys_are_unique() -> None:
    keys = [m.key for m in SEED_MAPPINGS]
    assert len(keys) == len(set(keys))


def test_sync_is_idempotent(session: Session) -> None:
    first = sync_seed_mappings(session)
    assert first.added == len(SEED_MAPPINGS)
    second = sync_seed_mappings(session)
    assert (second.added, second.updated, second.removed) == (0, 0, 0)
    assert session.scalars(select(ActionMapping)).all().__len__() == len(SEED_MAPPINGS)


def test_sync_fixes_drift_and_removes_stale_seed_rows(session: Session) -> None:
    sync_seed_mappings(session)
    row = session.scalars(
        select(ActionMapping).where(
            ActionMapping.raw_action == "ריבית", ActionMapping.institution == Institution.EXCELLENCE
        )
    ).one()
    row.normalized_type = TransactionType.DIVIDEND
    session.add(
        ActionMapping(
            institution=Institution.SPARK,
            raw_action="old seed action",
            normalized_type=TransactionType.BUY,
            is_seed=True,
        )
    )
    session.flush()
    result = sync_seed_mappings(session)
    assert (result.added, result.updated, result.removed) == (0, 1, 1)
    assert row.normalized_type is TransactionType.INTEREST


def test_portfolio_rows_coexist_with_seeds_and_are_kept(session: Session) -> None:
    one, two = Portfolio(name="one"), Portfolio(name="two")
    session.add_all([one, two])
    session.flush()
    session.add(
        ActionMapping(
            portfolio_id=one.id,
            institution=Institution.EXCELLENCE,
            raw_action="ריבית",
            normalized_type=TransactionType.DIVIDEND,
            is_seed=False,
        )
    )
    session.add(
        ActionMapping(
            portfolio_id=two.id,
            institution=Institution.KRAKEN,
            raw_action="withdrawal",
            normalized_type=TransactionType.CASH_WITHDRAWAL,
            is_seed=False,
        )
    )
    session.flush()
    result = sync_seed_mappings(session)
    assert result.added == len(SEED_MAPPINGS)  # every seed, whatever the portfolios' rows say
    rows = session.scalars(
        select(ActionMapping)
        .where(
            ActionMapping.raw_action == "ריבית", ActionMapping.institution == Institution.EXCELLENCE
        )
        .order_by(ActionMapping.is_seed.desc())
    ).all()
    assert [(r.is_seed, r.portfolio_id, r.normalized_type) for r in rows] == [
        (True, None, TransactionType.INTEREST),
        (False, one.id, TransactionType.DIVIDEND),
    ]
    # and a later sync changes nothing
    again = sync_seed_mappings(session)
    assert (again.added, again.updated, again.removed) == (0, 0, 0)
    assert session.scalars(
        select(ActionMapping.portfolio_id).where(
            ActionMapping.raw_action == "withdrawal", ActionMapping.portfolio_id.is_not(None)
        )
    ).all() == [two.id]


def test_scope_constraints(session: Session) -> None:
    portfolio = Portfolio(name="p")
    session.add(portfolio)
    session.flush()
    for kwargs in (
        {"is_seed": True, "portfolio_id": portfolio.id},
        {"is_seed": False, "portfolio_id": None},
    ):
        with pytest.raises(IntegrityError), session.begin_nested():
            session.add(
                ActionMapping(
                    institution=Institution.KRAKEN,
                    raw_action="x",
                    normalized_type=TransactionType.BUY,
                    **kwargs,
                )
            )
            session.flush()
    # one row per key among the seeds, and among a portfolio's rows
    for pid, seed in ((None, True), (portfolio.id, False)):
        row = {
            "institution": Institution.KRAKEN,
            "raw_action": "y",
            "normalized_type": TransactionType.BUY,
            "portfolio_id": pid,
            "is_seed": seed,
        }
        session.add(ActionMapping(**row))
        session.flush()
        with pytest.raises(IntegrityError), session.begin_nested():
            session.add(ActionMapping(**row))
            session.flush()

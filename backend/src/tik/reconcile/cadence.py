"""The report an account expects (`ReportCadence`): the user's choice, else detected from its
source. See docs/plan/12-user-interface.md, "Staying up to date".

The institution decides it, except for a managers' insurance policy (Clal's, Phoenix's): an account
of the same institution and kind as that company's pension fund, but tik reads only its yearly
report. It is told by the reports it holds, so nothing is stored and accounts from before this
rule follow it too.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from tik.db.enums import ImportStatus, Institution, ReportCadence
from tik.db.models import Account, Import
from tik.importers import clal_policy, phoenix_policy
from tik.importers.manual import MANUAL_PREFIX

# The institutions with a policy tik reads only yearly, and the policy parsers' version prefix.
POLICY_PREFIXES = {
    Institution.CLAL: clal_policy.POLICY_PREFIX,
    Institution.PHOENIX: phoenix_policy.POLICY_PREFIX,
}


def detected_cadence(session: Session, account: Account) -> ReportCadence:
    """What the account's source reports: yearly when every official report it holds is a
    policy's (a manual file, or a period tik estimated, says nothing about the source)."""
    if (prefix := POLICY_PREFIXES.get(account.institution)) is not None:
        versions = session.scalars(
            select(Import.parser_version).where(
                Import.account_id == account.id,
                Import.status == ImportStatus.COMMITTED,
                Import.report_kind.is_not(None),  # not the rows tik derives itself
            )
        )
        official = [v or "" for v in versions if not (v or "").startswith(MANUAL_PREFIX)]
        if official and all(v.startswith(prefix) for v in official):
            return ReportCadence.YEARLY
    return account.institution.default_cadence


def expected_cadence(session: Session, account: Account) -> ReportCadence:
    return account.report_cadence or detected_cadence(session, account)

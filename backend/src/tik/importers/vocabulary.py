"""Everything tik may print of a failed file's text: the labels its parsers know and the report
actions its seed mappings name (see `tik.diagnostics.mask`). Labels only, never data values, and
never a user's own action mappings: those can be any text a person typed (Phase 11b, decision 12).
"""

from __future__ import annotations

from functools import cache

from tik.db.seed import SEED_MAPPINGS
from tik.diagnostics import vocabulary
from tik.importers import (
    added,
    added_mortgage,
    clal,
    clal_policy,
    excellence,
    ibkr,
    kraken,
    manual,
    otsar,
    otsar_mortgage,
    otsar_mortgage_notice,
    phoenix,
    phoenix_policy,
    spark,
)
from tik.marketdata import catalog, fund_catalog, maya, pension_tracks, tase_history

PARSER_VOCABULARIES: dict[str, frozenset[str]] = {
    "added": added.VOCABULARY,
    "added_mortgage": added_mortgage.VOCABULARY,
    "clal": clal.VOCABULARY,
    "clal_policy": clal_policy.VOCABULARY,
    "excellence": excellence.VOCABULARY,
    "ibkr": ibkr.VOCABULARY,
    "kraken": kraken.VOCABULARY,
    "manual": manual.VOCABULARY,
    "otsar": otsar.VOCABULARY,
    "otsar_mortgage": otsar_mortgage.VOCABULARY,
    "otsar_mortgage_notice": otsar_mortgage_notice.VOCABULARY,
    "phoenix": phoenix.VOCABULARY,
    "phoenix_policy": phoenix_policy.VOCABULARY,
    "spark": spark.VOCABULARY,
    # The readers outside `importers/` (public files and price files uploaded by hand).
    "catalog": catalog.VOCABULARY,
    "fund_catalog": fund_catalog.VOCABULARY,
    "maya": maya.VOCABULARY,
    "pension_tracks": pension_tracks.VOCABULARY,
    "tase_history": tase_history.VOCABULARY,
}


@cache
def known_vocabulary() -> frozenset[str]:
    """The union of every parser's `VOCABULARY` and the seed mappings' report action texts."""
    actions = vocabulary(m.raw_action for m in SEED_MAPPINGS)
    return frozenset().union(actions, *PARSER_VOCABULARIES.values())

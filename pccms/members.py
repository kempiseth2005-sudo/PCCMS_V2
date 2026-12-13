"""Gateway to the insurer's MAIN database. This is the ONLY module the clinic and officer pages use for policy data.

Today it talks to the simulated main database (maindb.py, a separate SQLite file). When the real core system is
available, write a class with the same methods (search_insureds, get_insured, beneficiaries_of, get_beneficiary,
policies_of_beneficiary, get_policy, covers, register_claim, registration_by_notice) and select it with
PCCMS_MEMBER_SOURCE. No page, form or rule has to change.
"""

import os

from . import maindb
from .core import today

SOURCE_NAME = os.environ.get("PCCMS_MEMBER_SOURCE", "simulated")
MainDbError = maindb.MainDbError
norm_policy = maindb.norm


class SimulatedSource:
    name = "simulated"
    search_insureds = staticmethod(maindb.search_insureds)
    search_coverage = staticmethod(maindb.search_coverage)
    get_insured = staticmethod(maindb.get_insured)
    beneficiaries_of = staticmethod(maindb.beneficiaries_of)
    get_beneficiary = staticmethod(maindb.get_beneficiary)
    policies_of_beneficiary = staticmethod(maindb.policies_of_beneficiary)
    get_policy = staticmethod(maindb.get_policy)
    covers = staticmethod(maindb.covers)
    register_claim = staticmethod(maindb.register_claim)
    registration_by_notice = staticmethod(maindb.registration_by_notice)


def source():
    if SOURCE_NAME == "simulated":
        return SimulatedSource()
    raise RuntimeError("Unknown PCCMS_MEMBER_SOURCE '%s'. Add a source class in members.py." % SOURCE_NAME)


def policy_state(p, on=None):
    """'active', 'not_active' (suspended/cancelled) or 'expired' for a policy row.
    `on` is the admit date being checked (default today): 'expired' then means the date is outside the policy period."""
    if p["status"] != "active":
        return "not_active"
    return "active" if p["period_start"] <= (on or today()) <= p["period_end"] else "expired"


def check_card(beneficiary, policies, entered):
    """Result of showing a card for this patient: (result, matching policy or None).
    The number printed on the card must be one of the policies that cover this beneficiary."""
    if beneficiary is None:
        return "not_found", None
    hit = next((p for p in policies if norm_policy(p["policy_no"]) == norm_policy(entered)), None)
    if hit is None:
        return "card_mismatch", None
    state = policy_state(hit)
    return ("valid" if state == "active" else state), hit

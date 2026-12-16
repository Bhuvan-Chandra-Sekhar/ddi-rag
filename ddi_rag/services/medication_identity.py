"""
services/medication_identity.py — RxNorm-based medication identity resolution
(architecture doc, roadmap Phase 2).

Resolution never silently guesses: only an unambiguous rxcui.json hit is
auto-confirmed. An approximate/fuzzy RxNorm match comes back with
identity_confirmed=False, and every screen that uses it says which drug the
typed name was read as.

"RxNorm could not be reached" is its own outcome (service_unavailable), never
cached and never confused with "no such drug": a short outage must not leave a
medicine unidentified for the rest of the process's life, or in the database
for good.
"""

import logging
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import Callable, List, Optional, Sequence

import requests
from sqlalchemy import or_

from models import ClinicalRule, Medication

log = logging.getLogger("ddi.medication_identity")

_RXNORM_BASE    = "https://rxnav.nlm.nih.gov/REST"
_RXNORM_TIMEOUT = 5
_MAX_PARALLEL_LOOKUPS = 6

# Bump when the resolution logic itself changes (not RxNorm's own data) —
# recorded on every Medication row so a historical decision can always be
# traced back to the method/version that produced it.
RESOLUTION_VERSION = "medication-identity-v2"


# The three lookups below RAISE on a network or HTTP failure. lru_cache does
# not cache an exception, so only real answers (including a real "not found")
# are remembered.

@lru_cache(maxsize=1024)
def _lookup_exact_rxcui(name: str) -> Optional[str]:
    r = requests.get(
        f"{_RXNORM_BASE}/rxcui.json",
        params={"name": name, "search": 1},
        timeout=_RXNORM_TIMEOUT,
    )
    r.raise_for_status()
    ids = r.json().get("idGroup", {}).get("rxnormId") or []
    return ids[0] if ids else None


@lru_cache(maxsize=1024)
def _lookup_approximate_rxcui(name: str) -> Optional[str]:
    r = requests.get(
        f"{_RXNORM_BASE}/approximateTerm.json",
        params={"term": name, "maxEntries": 1},
        timeout=_RXNORM_TIMEOUT,
    )
    r.raise_for_status()
    candidates = r.json().get("approximateGroup", {}).get("candidate") or []
    return candidates[0]["rxcui"] if candidates else None


@lru_cache(maxsize=1024)
def _fetch_ingredients(rxcui: str) -> List[str]:
    """Ingredient/multi-ingredient/precise-ingredient names for a combination
    product or single-ingredient drug (RxNorm term types IN, PIN, MIN)."""
    # RxNorm's `tty` param uses a literal `+` as an OR-separator (per
    # their own docs: tty=IN+PIN+MIN). Passing it via `params=` makes
    # requests percent-encode it to %2B, which RxNorm's API rejects
    # with a 400 — must be embedded directly in the URL to stay literal.
    r = requests.get(
        f"{_RXNORM_BASE}/rxcui/{rxcui}/related.json?tty=IN+PIN+MIN",
        timeout=_RXNORM_TIMEOUT,
    )
    r.raise_for_status()
    groups = r.json().get("relatedGroup", {}).get("conceptGroup") or []
    names: List[str] = []
    for group in groups:
        for prop in group.get("conceptProperties") or []:
            nm = prop.get("name")
            if nm and nm not in names:
                names.append(nm)
    return names


def clear_caches() -> None:
    """Reset memoized RxNorm lookups. Mainly for tests."""
    _lookup_exact_rxcui.cache_clear()
    _lookup_approximate_rxcui.cache_clear()
    _fetch_ingredients.cache_clear()


def _identity(rxcui=None, ingredients=None, exact=False, method="unresolved") -> dict:
    return {
        "rxcui": rxcui,
        "ingredients": ingredients or [],
        "matched_exactly": exact,
        "identity_confirmed": exact,
        "resolution_method": method,
    }


def resolve_medication_identity(display_name: str) -> dict:
    """
    Resolve free-text `display_name` to an RxCUI and ingredient list.

    Returns:
        rxcui              : str | None
        ingredients         : list[str]
        matched_exactly     : bool — True only for an unambiguous rxcui.json hit
        identity_confirmed  : bool — mirrors matched_exactly; an approximate
                                     match is never auto-confirmed
        resolution_method   : "exact_match" | "approximate_match" |
                              "unresolved" | "service_unavailable"
    """
    name = display_name.strip().lower()
    if not name:
        return _identity()

    try:
        rxcui = _lookup_exact_rxcui(name)
        exact = rxcui is not None
        if rxcui is None:
            rxcui = _lookup_approximate_rxcui(name)
        if rxcui is None:
            return _identity()
        ingredients = _fetch_ingredients(rxcui)
    except Exception:
        # No drug name in the message: it may be whatever a guest typed.
        log.warning("RxNorm lookup failed", exc_info=True)
        return _identity(method="service_unavailable")

    return _identity(rxcui, ingredients, exact, "exact_match" if exact else "approximate_match")


def resolve_many(names: Sequence[str], resolver: Callable[[str], dict] = None) -> List[dict]:
    """Resolve several names at once, results in the same order. One lookup
    can take several seconds, so doing them one after another adds up."""
    resolver = resolver or resolve_medication_identity
    if not names:
        return []
    with ThreadPoolExecutor(max_workers=min(len(names), _MAX_PARALLEL_LOOKUPS)) as pool:
        return list(pool.map(resolver, names))


def names_for_rules(session, typed_name: str, identity: dict) -> List[str]:
    """
    The names to check one medicine under: its resolved ingredients, or the
    typed name when nothing resolved. When the match was only approximate, the
    typed name is checked too, but only if the rule table knows it — a guessed
    spelling must not hide a rule, and an unknown string adds nothing.
    """
    typed = typed_name.strip().lower()
    names = [n.strip().lower() for n in identity.get("ingredients") or [] if n and n.strip()]
    if not names:
        return [typed] if typed else []
    if not identity.get("identity_confirmed") and typed not in names:
        known = session.query(ClinicalRule.id).filter(
            or_(ClinicalRule.ingredient_a == typed, ClinicalRule.ingredient_b == typed)
        ).first()
        if known:
            names.append(typed)
    return list(dict.fromkeys(names))


def get_or_create_medication(session, display_name: str) -> Medication:
    """
    Return the Medication row for `display_name`, resolving it via RxNorm if it
    is new or was never identified (so an earlier outage does not stick). Rows
    with identity_confirmed=False are approximate or unresolved.
    """
    name = display_name.strip()
    existing = session.query(Medication).filter_by(display_name=name).first()
    if existing and existing.rxcui:
        return existing

    resolution = resolve_medication_identity(name)
    medication = existing or Medication(display_name=name)
    medication.rxcui = resolution["rxcui"]
    medication.ingredients = resolution["ingredients"] or None
    medication.identity_confirmed = resolution["identity_confirmed"]
    medication.resolution_method = resolution["resolution_method"]
    medication.resolution_version = RESOLUTION_VERSION
    session.add(medication)
    session.flush()
    return medication


def stored_identity(session, display_name: str) -> dict:
    """What is already saved about a medicine name. No network call."""
    row = session.query(Medication).filter_by(display_name=display_name.strip()).first()
    if not row:
        return _identity()
    return _identity(row.rxcui, list(row.ingredients or []), bool(row.identity_confirmed),
                     row.resolution_method or "unresolved")

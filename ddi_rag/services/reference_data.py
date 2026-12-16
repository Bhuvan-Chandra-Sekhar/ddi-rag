"""
services/reference_data.py — Load and read Stockley's Drug Interactions
(9th ed.), a licensed reference work, as REFERENCE material beside the rule
engine.

Rules this module keeps:
    - The source has no severity ratings, so none are invented. Pairs it adds
      to clinical_rules are DRAFT with severity UNKNOWN; nothing becomes
      APPROVED without a reviewer (services/clinical_rules.review_rule).
    - A "no_interaction" label is stored as reference only. It never creates a
      rule or a finding, because absence of a finding must not read as safe.
    - The book's text stays in the reference_* tables. A new rule's
      clinical_effect is neutral wording written here, never book text,
      because clinical_effect is shown to unauthenticated guests.
    - Loading is local-only (scripts/ingest_stockley.py refuses hosted
      databases) and reading is off unless config.STOCKLEY_ENABLED is true.
"""

import csv
import json
import logging
import re
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Set

from enums import FindingType, RuleStatus, Severity
from models import (
    ClinicalRule, ReferenceCitation, ReferenceMonograph, ReferencePairLink,
)

log = logging.getLogger("ddi.reference_data")

SOURCE_DATASET = "stockley-9"
RULE_VERSION = "stockley-9th-v1"

# Outcomes that may become a DRAFT rule. "no_interaction" is deliberately absent.
_RULE_OUTCOMES = {"interaction", "mixed", "unclear"}

# Index headwords such as "aspirin or paracetamol" are not single drug names.
_NOT_A_NAME = re.compile(r";| or ")

csv.field_size_limit(2**31 - 1)


def _clean(value) -> str:
    return (value or "").strip().lower()


def _to_int(value) -> Optional[int]:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def pair_key(a: str, b: str) -> str:
    left, right = sorted([_clean(a), _clean(b)])
    return f"{left}||{right}"


def build_name_variants(synonym_rows: Iterable[Dict[str, str]]) -> Dict[str, Set[str]]:
    """
    {canonical name -> alternate names}. synonyms.csv rows are
    (name = the alternate, e.g. a US name; synonym = the canonical name the
    book's pairs use), e.g. ("acetaminophen", "paracetamol").
    """
    variants: Dict[str, Set[str]] = defaultdict(set)
    for row in synonym_rows:
        alternate, canonical = _clean(row.get("name")), _clean(row.get("synonym"))
        if not alternate or not canonical or alternate == canonical:
            continue
        if _NOT_A_NAME.search(alternate) or _NOT_A_NAME.search(canonical):
            continue
        variants[canonical].add(alternate)
    return variants


def _names_for(drug: str, variants: Dict[str, Set[str]]) -> List[str]:
    return sorted({drug} | variants.get(drug, set()))


def _read_csv(path: Path):
    with open(path, newline="", encoding="utf-8") as f:
        yield from csv.DictReader(f)


def ingest_stockley(session, data_dir, limit: Optional[int] = None) -> Dict[str, int]:
    """
    Load monographs, citations, pair links and DRAFT rules from the dataset
    folder (monographs.csv, interaction_pairs.csv, synonyms.csv,
    stockley_ddi.sqlite). Idempotent: existing monographs, links and rule
    keys are left alone. Only drug-to-drug rows are loaded; class-level rows
    ("ACE inhibitors") wait for a reviewed expansion step.
    """
    data_dir = Path(data_dir)
    variants = build_name_variants(_read_csv(data_dir / "synonyms.csv"))

    counts = {
        "monographs": 0, "citations": 0, "links": 0, "rules": 0,
        "pairs_read": 0, "skipped_not_drug_pair": 0, "skipped_no_monograph": 0,
        "no_interaction_reference_only": 0,
    }

    # ── Monographs ────────────────────────────────────────────────────────
    known_monos = {row[0] for row in session.query(ReferenceMonograph.mono_id).all()}
    new_monos: Set[str] = set()
    for row in _read_csv(data_dir / "monographs.csv"):
        mono_id = (row.get("mono_id") or "").strip()
        if not mono_id or mono_id in known_monos:
            continue
        session.add(ReferenceMonograph(
            mono_id=mono_id, title=(row.get("title") or "").strip(),
            chapter=row.get("chapter") or None,
            book_page_start=_to_int(row.get("book_page_start")),
            book_page_end=_to_int(row.get("book_page_end")),
            summary=row.get("summary") or None,
            clinical_evidence=row.get("clinical_evidence") or None,
            mechanism=row.get("mechanism") or None,
            importance_and_management=row.get("importance_and_management") or None,
            outcome=row.get("outcome") or None,
            management_cues=row.get("management") or None,
            evidence_cues=row.get("evidence_cues") or None,
            source_dataset=SOURCE_DATASET,
        ))
        new_monos.add(mono_id)
        counts["monographs"] += 1
    session.flush()
    all_monos = known_monos | new_monos

    # ── Citations (only for monographs added in this run) ────────────────
    if new_monos:
        con = sqlite3.connect(f"file:{(data_dir / 'stockley_ddi.sqlite').as_posix()}?mode=ro", uri=True)
        try:
            for mono_id, ref_no, citation in con.execute(
                "SELECT mono_id, ref_no, citation FROM monograph_references"
            ):
                if mono_id in new_monos and citation:
                    session.add(ReferenceCitation(mono_id=mono_id, ref_no=ref_no, citation=citation))
                    counts["citations"] += 1
        finally:
            con.close()
        session.flush()

    # ── Pairs: links, and DRAFT rules for pairs nothing else covers ──────
    existing_rule_keys = {row[0] for row in session.query(ClinicalRule.pair_key).all()}
    existing_links = {(r[0], r[1]) for r in session.query(ReferencePairLink.pair_key, ReferencePairLink.mono_id).all()}

    for i, row in enumerate(_read_csv(data_dir / "interaction_pairs.csv")):
        if limit is not None and i >= limit:
            break
        counts["pairs_read"] += 1
        if row.get("drug_a_kind") != "drug" or row.get("drug_b_kind") != "drug":
            counts["skipped_not_drug_pair"] += 1
            continue

        drug_a, drug_b = _clean(row.get("drug_a")), _clean(row.get("drug_b"))
        if not drug_a or not drug_b or drug_a == drug_b:
            continue
        outcome = (row.get("pair_outcome") or "").strip()
        mono_id = (row.get("mono_id") or "").strip()
        keys = {
            pair_key(x, y): tuple(sorted([x, y]))
            for x in _names_for(drug_a, variants) for y in _names_for(drug_b, variants)
        }

        if mono_id and mono_id not in all_monos:
            counts["skipped_no_monograph"] += 1
            mono_id = ""
        if mono_id:
            for key, (x, y) in keys.items():
                if (key, mono_id) in existing_links:
                    continue
                existing_links.add((key, mono_id))
                session.add(ReferencePairLink(
                    pair_key=key, ingredient_a=x, ingredient_b=y, mono_id=mono_id,
                    link_status=row.get("link_status") or None,
                    link_confidence=row.get("link_confidence") or None,
                    pair_outcome=outcome or None,
                    pair_outcome_evidence=row.get("pair_outcome_evidence") or None,
                    management_cues=row.get("management") or None,
                    evidence_cues=row.get("evidence_level_cues") or None,
                    book_pages=row.get("book_pages") or None,
                    source_dataset=SOURCE_DATASET,
                ))
                counts["links"] += 1

        if outcome == "no_interaction":
            counts["no_interaction_reference_only"] += 1
            continue
        if outcome not in _RULE_OUTCOMES:
            continue
        # Another source already covers this pair under any spelling: leave it.
        if any(k in existing_rule_keys for k in keys):
            continue
        for key, (x, y) in keys.items():
            existing_rule_keys.add(key)
            session.add(ClinicalRule(
                rule_type=FindingType.DDI, pair_key=key, ingredient_a=x, ingredient_b=y,
                clinical_effect=(
                    f"Stockley's Drug Interactions (9th ed.) lists a possible interaction "
                    f"between {x} and {y}. This has not been reviewed by a pharmacist."
                ),
                severity=Severity.UNKNOWN,
                source_description=f"Stockley's 9th ed., {row.get('mono_title') or ''}, p.{row.get('book_pages') or ''}",
                source_dataset=SOURCE_DATASET, status=RuleStatus.DRAFT, rule_version=RULE_VERSION,
            ))
            counts["rules"] += 1
        if counts["rules"] % 5000 < len(keys):
            session.flush()

    session.flush()
    log.info("Stockley load: %s", counts)
    return counts


# ── Reading (clinical staff only; caller checks config.STOCKLEY_ENABLED) ─────

def reference_for_pair(session, drug_a: str, drug_b: str, max_citations: int = 30) -> List[dict]:
    """Monographs that discuss this ingredient pair, with text and citations."""
    links = (
        session.query(ReferencePairLink)
        .filter(ReferencePairLink.pair_key == pair_key(drug_a, drug_b))
        .order_by(ReferencePairLink.id).all()
    )
    out, seen = [], set()
    for link in links:
        if link.mono_id in seen:
            continue
        seen.add(link.mono_id)
        mono = session.get(ReferenceMonograph, link.mono_id)
        if mono is None:
            continue
        citations = (
            session.query(ReferenceCitation).filter_by(mono_id=mono.mono_id)
            .order_by(ReferenceCitation.ref_no).limit(max_citations).all()
        )
        out.append({
            "mono_id": mono.mono_id,
            "title": mono.title,
            "book_pages": link.book_pages,
            "pair_outcome": link.pair_outcome,
            "pair_outcome_evidence": link.pair_outcome_evidence,
            "link_confidence": link.link_confidence,
            "management_cues": [c for c in (link.management_cues or "").split("|") if c],
            "evidence_cues": [c for c in (link.evidence_cues or "").split("|") if c],
            "summary": mono.summary,
            "clinical_evidence": mono.clinical_evidence,
            "mechanism": mono.mechanism,
            "importance_and_management": mono.importance_and_management,
            "citations": [{"ref_no": c.ref_no, "citation": c.citation} for c in citations],
            "severity_note": "This source carries no severity rating.",
        })
    return out

"""
Tests for the licensed reference data (Stockley's) loader and its read paths.

Every fixture here is synthetic text written for these tests — real Stockley's
text must never be committed. What these tests pin down:

  * loading is idempotent and never invents a severity or approves a rule;
  * a "no_interaction" label never becomes a rule (absence must not read as safe);
  * the book's text never lands in clinical_effect, which guests can see;
  * name variants (UK/US) both find the same monograph;
  * the API serves the text to clinical staff only, and only when enabled;
  * the loader refuses any database that is not a local SQLite file.
"""

import csv
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

from flask_jwt_extended import create_access_token

from app import flask_app
from core.rate_limit import limiter
from database import get_session, init_db
from enums import (
    FindingType, ReviewStatus, RuleStatus, SafetyCaseState, Severity, UserRole,
    PrescriptionStatus,
)
from models import (
    ClinicalProfileSnapshot, ClinicalRule, Finding, Medication, Organization,
    Patient, Prescription, ReferenceCitation, ReferenceMonograph,
    ReferencePairLink, User,
)
from services.clinical_rules import evaluate_ddi_pairs
from services.reference_data import (
    build_name_variants, ingest_stockley, pair_key, reference_for_pair,
)
from services.safety_case import create_case, transition_case

REPO_ROOT = Path(__file__).resolve().parent.parent
MARKER = "SYNTHETIC-BOOK-TEXT"

MONO_COLUMNS = [
    "mono_id", "title", "chapter", "book_page_start", "book_page_end", "pdf_page_start",
    "summary", "clinical_evidence", "mechanism", "importance_and_management",
    "other_sections", "outcome", "management", "evidence_cues", "n_references",
]
PAIR_COLUMNS = [
    "drug_a", "drug_b", "drug_a_kind", "drug_b_kind", "mono_id", "mono_title", "book_pages",
    "link_status", "link_confidence", "pair_outcome", "pair_outcome_evidence",
    "management", "evidence_level_cues",
]


def _write_csv(path, columns, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=columns)
        writer.writeheader()
        for row in rows:
            writer.writerow({c: row.get(c, "") for c in columns})


def make_dataset(tmp_path, s):
    """A tiny dataset, every name made unique by suffix `s`."""
    m1, m2, m3 = f"T{s}-1", f"T{s}-2", f"T{s}-3"
    mono = lambda mid, title: {
        "mono_id": mid, "title": title, "chapter": "Chapter T", "book_page_start": "10",
        "book_page_end": "11", "summary": f"{MARKER} summary {mid}",
        "clinical_evidence": f"{MARKER} evidence {mid}", "mechanism": f"{MARKER} mechanism {mid}",
        "importance_and_management": f"{MARKER} management {mid}", "outcome": "interaction",
    }
    _write_csv(tmp_path / "monographs.csv", MONO_COLUMNS, [
        mono(m1, f"Ukdrug{s} + Partner{s}"), mono(m2, f"Noint{s} + Other{s}"), mono(m3, f"Pre{s} + Exist{s}"),
    ])
    _write_csv(tmp_path / "synonyms.csv", ["name", "synonym"], [
        {"name": f"usdrug{s}", "synonym": f"ukdrug{s}"},
        {"name": f"bad or name{s}", "synonym": f"ukdrug{s}"},   # not a drug name: ignored
    ])
    pair = lambda a, b, mid, outcome, kind_b="drug": {
        "drug_a": a, "drug_b": b, "drug_a_kind": "drug", "drug_b_kind": kind_b, "mono_id": mid,
        "mono_title": f"title {mid}", "book_pages": "10", "link_status": "confirmed",
        "link_confidence": "high", "pair_outcome": outcome,
        "pair_outcome_evidence": f"{MARKER} sentence", "management": "caution", "evidence_level_cues": "established",
    }
    _write_csv(tmp_path / "interaction_pairs.csv", PAIR_COLUMNS, [
        pair(f"ukdrug{s}", f"partner{s}", m1, "interaction"),
        pair(f"noint{s}", f"other{s}", m2, "no_interaction"),
        pair(f"classa{s}", f"classb{s}", m1, "interaction", kind_b="group"),
        pair(f"pre{s}", f"exist{s}", m3, "interaction"),
    ])
    con = sqlite3.connect(tmp_path / "stockley_ddi.sqlite")
    con.execute("CREATE TABLE monograph_references(mono_id TEXT, ref_no INT, citation TEXT)")
    con.executemany("INSERT INTO monograph_references VALUES (?,?,?)", [
        (m1, 1, f"{MARKER} citation 1"), (m1, 2, f"{MARKER} citation 2"), (m3, 1, f"{MARKER} citation 3"),
    ])
    con.commit()
    con.close()
    return {"suffix": s, "m1": m1, "m2": m2, "m3": m3}


def _load(tmp_path):
    init_db()
    s = uuid.uuid4().hex[:8]
    ids = make_dataset(tmp_path, s)
    with get_session() as session:
        # A rule from another source already covers this pair; it must survive.
        session.add(ClinicalRule(
            rule_type=FindingType.DDI, pair_key=pair_key(f"pre{s}", f"exist{s}"),
            ingredient_a=f"pre{s}", ingredient_b=f"exist{s}", clinical_effect="from another source",
            severity=Severity.MAJOR, source_dataset="other", status=RuleStatus.DRAFT, rule_version="x",
        ))
    with get_session() as session:
        counts = ingest_stockley(session, tmp_path)
    return ids, counts


def test_name_variants_ignore_entries_that_are_not_single_drug_names():
    variants = build_name_variants([
        {"name": "Acetaminophen", "synonym": "Paracetamol"},
        {"name": "aspirin or paracetamol", "synonym": "paracetamol"},
        {"name": "5-fu; 5-fluorouracil", "synonym": "fluorouracil"},
        {"name": "same", "synonym": "same"},
    ])
    assert variants == {"paracetamol": {"acetaminophen"}}


def test_load_adds_monographs_citations_links_and_draft_rules(tmp_path):
    ids, counts = _load(tmp_path)
    s = ids["suffix"]
    assert counts["monographs"] == 3
    assert counts["citations"] == 3
    assert counts["skipped_not_drug_pair"] == 1
    assert counts["no_interaction_reference_only"] == 1
    with get_session() as session:
        assert session.get(ReferenceMonograph, ids["m1"]).summary.startswith(MARKER)
        assert session.query(ReferenceCitation).filter_by(mono_id=ids["m1"]).count() == 2
        # one link per spelling of the pair: UK name and the US alternate
        keys = {l.pair_key for l in session.query(ReferencePairLink).filter_by(mono_id=ids["m1"])}
        assert keys == {pair_key(f"ukdrug{s}", f"partner{s}"), pair_key(f"usdrug{s}", f"partner{s}")}


def test_loading_twice_changes_nothing(tmp_path):
    ids, _ = _load(tmp_path)
    with get_session() as session:
        again = ingest_stockley(session, tmp_path)
    assert (again["monographs"], again["citations"], again["links"], again["rules"]) == (0, 0, 0, 0)


def test_new_rules_are_draft_unknown_and_nothing_is_approved(tmp_path):
    ids, _ = _load(tmp_path)
    s = ids["suffix"]
    with get_session() as session:
        rules = session.query(ClinicalRule).filter(
            ClinicalRule.source_dataset == "stockley-9",
            ClinicalRule.pair_key.like(f"%{s}%"),
        ).all()
        assert rules, "expected a rule for the interacting pair"
        assert all(r.severity == Severity.UNKNOWN and r.status == RuleStatus.DRAFT for r in rules)
        # DRAFT rows surface as an UNKNOWN finding, never as a confirmed one.
        findings = evaluate_ddi_pairs(session, [f"usdrug{s}", f"partner{s}"])
        assert [f["type"].value for f in findings] == ["unknown"]


def test_no_interaction_label_is_reference_only_and_never_a_rule_or_finding(tmp_path):
    ids, _ = _load(tmp_path)
    s = ids["suffix"]
    with get_session() as session:
        assert session.query(ClinicalRule).filter_by(pair_key=pair_key(f"noint{s}", f"other{s}")).count() == 0
        assert evaluate_ddi_pairs(session, [f"noint{s}", f"other{s}"]) == []
        link = session.query(ReferencePairLink).filter_by(pair_key=pair_key(f"noint{s}", f"other{s}")).one()
        assert link.pair_outcome == "no_interaction"


def test_book_text_never_reaches_a_rule_the_guest_api_can_show(tmp_path):
    ids, _ = _load(tmp_path)
    s = ids["suffix"]
    with get_session() as session:
        for r in session.query(ClinicalRule).filter(ClinicalRule.pair_key.like(f"%{s}%")):
            assert MARKER not in (r.clinical_effect or "")
            assert MARKER not in (r.source_description or "")

    limiter.reset()
    client = flask_app.test_client()
    with patch("routes.public.resolve_medication_identity", side_effect=lambda n: {
        "rxcui": None, "ingredients": [n.strip().lower()], "matched_exactly": False,
        "identity_confirmed": False, "resolution_method": "unresolved",
    }):
        resp = client.post("/api/self-check", json={"medications": [f"usdrug{s}", f"partner{s}"]})
    assert resp.status_code == 200
    assert resp.get_json()["findings"], "the pair should still be flagged for review"
    assert MARKER not in resp.get_data(as_text=True)


def test_existing_rule_from_another_source_is_left_alone_but_gets_the_reference_link(tmp_path):
    ids, _ = _load(tmp_path)
    s = ids["suffix"]
    key = pair_key(f"pre{s}", f"exist{s}")
    with get_session() as session:
        rules = session.query(ClinicalRule).filter_by(pair_key=key).all()
        assert len(rules) == 1 and rules[0].source_dataset == "other" and rules[0].severity == Severity.MAJOR
        assert session.query(ReferencePairLink).filter_by(pair_key=key, mono_id=ids["m3"]).count() == 1


def test_both_spellings_find_the_monograph_with_its_citations(tmp_path):
    ids, _ = _load(tmp_path)
    s = ids["suffix"]
    with get_session() as session:
        for name in (f"ukdrug{s}", f"usdrug{s}"):
            (ref,) = reference_for_pair(session, name, f"partner{s}")
            assert ref["mono_id"] == ids["m1"]
            assert ref["importance_and_management"].startswith(MARKER)
            assert [c["ref_no"] for c in ref["citations"]] == [1, 2]
            assert ref["severity_note"] == "This source carries no severity rating."
        assert reference_for_pair(session, f"ukdrug{s}", f"nobody{s}") == []


# ── API ──────────────────────────────────────────────────────────────────────

def _staff_token(role):
    with get_session() as session:
        org = Organization(name=f"Ref Org {uuid.uuid4().hex[:6]}")
        session.add(org)
        session.flush()
        user = User(organization_id=org.id, email=f"ref-{uuid.uuid4().hex[:8]}@example.com",
                    password_hash="x", role=role)
        session.add(user)
        session.flush()
        ids = (org.id, user.id)
    with flask_app.app_context():
        return ids[0], ids[1], create_access_token(identity=ids[1])


def test_reference_endpoint_is_off_by_default_even_for_staff(tmp_path):
    ids, _ = _load(tmp_path)
    _, _, token = _staff_token(UserRole.PHARMACIST)
    with patch("routes.clinical.STOCKLEY_ENABLED", False):
        resp = flask_app.test_client().get(
            f"/v1/reference/pair?a=ukdrug{ids['suffix']}&b=partner{ids['suffix']}",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert resp.status_code == 404
    assert resp.get_json()["error"] == "reference_unavailable"
    assert MARKER not in resp.get_data(as_text=True)


def test_reference_endpoint_serves_staff_and_refuses_patients_and_anonymous(tmp_path):
    ids, _ = _load(tmp_path)
    s = ids["suffix"]
    url = f"/v1/reference/pair?a=usdrug{s}&b=partner{s}"
    client = flask_app.test_client()
    with patch("routes.clinical.STOCKLEY_ENABLED", True):
        _, _, staff = _staff_token(UserRole.PHARMACIST)
        _, _, patient = _staff_token(UserRole.PATIENT)
        ok = client.get(url, headers={"Authorization": f"Bearer {staff}"})
        assert ok.status_code == 200
        assert ok.get_json()["references"][0]["mono_id"] == ids["m1"]
        assert client.get(url, headers={"Authorization": f"Bearer {patient}"}).status_code == 403
        assert client.get(url).status_code == 401
        bad = client.get("/v1/reference/pair?a=x&b=x", headers={"Authorization": f"Bearer {staff}"})
        assert bad.status_code == 400


def test_case_detail_attaches_reference_only_when_enabled(tmp_path):
    ids, _ = _load(tmp_path)
    s = ids["suffix"]
    with get_session() as session:
        org = Organization(name=f"Case Org {s}")
        session.add(org)
        session.flush()
        pharmacist = User(organization_id=org.id, email=f"refcase-{s}@example.com", password_hash="x", role=UserRole.PHARMACIST)
        session.add(pharmacist)
        session.flush()
        patient = Patient(organization_id=org.id, first_name="Ref", last_name="Case")
        medication = Medication(display_name=f"usdrug{s}")
        session.add_all([patient, medication])
        session.flush()
        prescription = Prescription(
            organization_id=org.id, patient_id=patient.id, prescriber_id=pharmacist.id,
            medication_id=medication.id, status=PrescriptionStatus.ACTIVE,
        )
        snapshot = ClinicalProfileSnapshot(patient_id=patient.id)
        session.add_all([prescription, snapshot])
        session.flush()
        case = create_case(session, org.id, prescription, snapshot)
        transition_case(session, case, SafetyCaseState.AWAITING_ANALYSIS)
        session.add(Finding(
            case_id=case.id, type=FindingType.UNKNOWN, severity=Severity.UNKNOWN,
            clinical_effect="draft rule match", review_status=ReviewStatus.PENDING,
            patient_factors={"ingredient_a": f"usdrug{s}", "ingredient_b": f"partner{s}"},
        ))
        session.flush()
        case_id, pharmacist_id = case.id, pharmacist.id
    with flask_app.app_context():
        token = create_access_token(identity=pharmacist_id)
    headers = {"Authorization": f"Bearer {token}"}
    client = flask_app.test_client()

    with patch("routes.clinical.STOCKLEY_ENABLED", False):
        off = client.get(f"/v1/safety-cases/{case_id}", headers=headers).get_json()
    assert off["reference_enabled"] is False
    assert off["findings"][0]["reference"] == []
    assert MARKER not in str(off)

    with patch("routes.clinical.STOCKLEY_ENABLED", True):
        on = client.get(f"/v1/safety-cases/{case_id}", headers=headers).get_json()
    assert on["reference_enabled"] is True
    assert on["findings"][0]["reference"][0]["mono_id"] == ids["m1"]


# ── The loader's own safety rail ─────────────────────────────────────────────

def test_loader_script_refuses_a_hosted_database():
    result = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "ingest_stockley.py"),
         "--db", "postgresql://user:pw@db.example.com/postgres"],
        capture_output=True, text=True, cwd=REPO_ROOT,
    )
    assert result.returncode != 0
    assert "local SQLite" in (result.stderr + result.stdout)

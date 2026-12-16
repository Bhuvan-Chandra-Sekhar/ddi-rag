"""
Regression tests for the pipeline fixes: clinic cases check ingredients (not
the typed words), an RxNorm outage is never remembered, guesses are reported,
and the index migration is safe to rerun.
"""

import os
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
import requests
from flask_jwt_extended import create_access_token

from app import flask_app
from database import get_session, init_db
from enums import FindingType, RuleStatus, Severity, UserRole
from models import ClinicalProfileSnapshot, ClinicalRule, Medication, Organization, Patient, User
from services import medication_identity as mi

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def clear_rxnorm_cache():
    mi.clear_caches()
    yield
    mi.clear_caches()


def _identity(ingredients, method="exact_match"):
    return {
        "rxcui": "1" if ingredients else None, "ingredients": ingredients,
        "matched_exactly": method == "exact_match", "identity_confirmed": method == "exact_match",
        "resolution_method": method,
    }


class _Resp:
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


def _working_rxnorm(url, params=None, timeout=None):
    if "rxcui.json" in url:
        return _Resp({"idGroup": {"rxnormId": ["11289"]}})
    return _Resp({"relatedGroup": {"conceptGroup": [{"conceptProperties": [{"name": "warfarin"}]}]}})


def test_an_rxnorm_outage_is_reported_and_not_remembered():
    with patch.object(mi.requests, "get", side_effect=requests.ConnectionError("down")):
        down = mi.resolve_medication_identity("coumadin")
    assert down["resolution_method"] == "service_unavailable"
    with patch.object(mi.requests, "get", side_effect=_working_rxnorm):
        up = mi.resolve_medication_identity("coumadin")
    assert up["ingredients"] == ["warfarin"]


def test_a_medicine_saved_during_an_outage_is_resolved_later():
    init_db()
    name = f"brand-{uuid.uuid4().hex[:8]}"
    with patch.object(mi.requests, "get", side_effect=requests.Timeout()):
        with get_session() as session:
            first_id = mi.get_or_create_medication(session, name).id
    with patch.object(mi.requests, "get", side_effect=_working_rxnorm):
        with get_session() as session:
            medication = mi.get_or_create_medication(session, name)
            assert medication.id == first_id
            assert medication.ingredients == ["warfarin"]
            assert session.query(Medication).filter_by(display_name=name).count() == 1


def test_a_clinic_case_with_brand_names_still_finds_the_interaction():
    init_db()
    s = uuid.uuid4().hex[:8]
    brands = {f"brandwarf{s}": [f"warf{s}"], f"brandasp{s}": [f"asp{s}"], f"brandallergy{s}": [f"asp{s}"]}

    def fake(name):
        return _identity(brands.get(name.strip().lower(), []))

    with get_session() as session:
        org = Organization(name=f"Pipeline Org {s}")
        session.add(org)
        session.flush()
        doctor = User(organization_id=org.id, email=f"pipe-{s}@example.com", password_hash="x", role=UserRole.PRESCRIBER)
        session.add(doctor)
        session.flush()
        patient = Patient(organization_id=org.id, first_name="Pipe", last_name="Line")
        session.add(patient)
        session.flush()
        session.add(ClinicalProfileSnapshot(
            patient_id=patient.id, medications=[f"brandasp{s}"], allergies=[f"brandallergy{s}"],
        ))
        first, second = sorted([f"warf{s}", f"asp{s}"])
        session.add(ClinicalRule(
            rule_type=FindingType.DDI, pair_key=f"{first}||{second}", ingredient_a=first, ingredient_b=second,
            clinical_effect="test", severity=Severity.MAJOR, status=RuleStatus.APPROVED, rule_version="t",
        ))
        patient_id, doctor_id = patient.id, doctor.id

    with flask_app.app_context():
        headers = {"Authorization": f"Bearer {create_access_token(identity=doctor_id)}"}
    client = flask_app.test_client()
    with patch("services.medication_identity.resolve_medication_identity", side_effect=fake), \
         patch("routes.clinical.resolve_medication_identity", side_effect=fake):
        rx = client.post("/v1/prescriptions", headers=headers,
                         json={"patient_id": patient_id, "medication_name": f"brandwarf{s}"})
        assert rx.status_code == 201
        created = client.post("/v1/safety-cases", headers=headers,
                              json={"prescription_id": rx.get_json()["prescription_id"]})
    assert created.status_code == 201
    body = created.get_json()
    assert {"ddi", "allergy"} <= {f["type"] for f in body["findings"]}
    assert body["ddi_coverage"]["pairs_approved"] == 1
    assert {r["input"]: r["checked_as"] for r in body["medication_readings"]} == {
        f"brandasp{s}": [f"asp{s}"], f"brandwarf{s}": [f"warf{s}"],
    }


def test_an_approximate_match_also_checks_the_typed_name_when_rules_know_it():
    init_db()
    typed = f"typed{uuid.uuid4().hex[:8]}"
    with get_session() as session:
        guess = _identity(["something-else"], "approximate_match")
        assert mi.names_for_rules(session, typed, guess) == ["something-else"]
        session.add(ClinicalRule(
            rule_type=FindingType.DDI, pair_key=f"other||{typed}", ingredient_a="other", ingredient_b=typed,
            severity=Severity.MAJOR, rule_version="t",
        ))
        session.flush()
        assert mi.names_for_rules(session, typed, guess) == ["something-else", typed]


def test_index_migration_changes_nothing_without_apply_and_can_rerun(tmp_path):
    db = f"sqlite:///{(tmp_path / 'm.db').as_posix()}"
    env = {**os.environ, "DATABASE_URL": db}
    old_schema = (
        "import sys; sys.path.insert(0, 'ddi_rag'); from database import init_db, engine; init_db(); "
        "c = engine.raw_connection(); c.execute('DROP INDEX ix_findings_case'); c.commit()"
    )
    subprocess.run([sys.executable, "-c", old_schema], cwd=REPO_ROOT, env=env, check=True)

    def run(*args):
        return subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "migrate_indexes.py"), *args],
            cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=True,
        ).stdout

    dry = run()
    assert "missing  ix_findings_case" in dry and "Nothing changed" in dry
    assert "creating uq_clinical_rules_pair_key" in run("--apply")
    assert "Nothing to create." in run("--apply")

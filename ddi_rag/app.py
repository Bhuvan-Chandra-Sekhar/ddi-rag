"""
app.py — Flask REST API for the DDI-RAG system.

Endpoints:
    GET  /api/health          — liveness check
    POST /api/auth/register   — create account
    POST /api/auth/login      — authenticate, receive JWT
    POST /api/query           — { prescription: str, top_k?: int }
                                 -> { detected_drugs: list, results: list }
                                 (JWT optional — works for anonymous callers too)
    POST /api/self-check      — routes/public.py: unauthenticated guest
                                 medication check, deterministic rule engine,
                                 no persistence (see that module's docstring)
    POST /api/explain         — routes/public.py: on-demand plain-language
                                 explanation for one /api/self-check finding

This API intentionally does not expose a pharmacy-finder or general-chatbot
endpoint — this app answers drug-interaction queries only. (Pharmacy lookup
still exists as an MCP tool in mcp_server.py for Claude Desktop, which is a
separate interface.)

Environment:
    Requires init_db() to be called before serving requests. Embeddings are
    a Cohere API call (services/evidence_store.py) — nothing to preload.
"""

import logging
import sys
import uuid
from pathlib import Path
from typing import Dict

# Allow imports from the ddi_rag package
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flask import Flask, request, send_from_directory
from sqlalchemy import text
from flask_cors import CORS
from flask_jwt_extended import get_jwt_identity, jwt_required
from werkzeug.exceptions import HTTPException

from core.auth import authenticate_user, configure_jwt, register_user
from core.authz import authorized_case, get_caller, require_role
from config import (
    ALLOWED_ORIGINS, DEFAULT_TOP_K, KILL_SWITCH_EXPLAIN, KILL_SWITCH_SELF_CHECK,
    MAX_PRESCRIPTION_LEN, MAX_TOP_K, PORT, PROTOTYPE_MODE,
)
from core.rate_limit import limiter
from database import get_session, init_db
from enums import FindingType, PrescriberDecision, ReviewStatus, Severity, UserRole
from models import (
    Finding, Intervention, Medication, Patient, PatientCommunication,
    Prescription, SafetyCase, User,
)
from pipeline.prescription_parsing import init_lookups, parse_prescription
from services.audit import record_audit_event
from services.rag_pipeline import answer_ddi, safe_str
from services.professional_workflow import (
    assess_findings_and_route, case_timeline, create_intervention,
    pharmacist_queue, record_prescriber_response,
)
from routes.clinical import clinical_bp
from routes.public import public_bp

log = logging.getLogger("ddi.app")


def _try_audit(**kwargs) -> None:
    """record_audit_event(), but audit logging must never become a second
    point of failure for a request whose outcome is already decided — if
    the database itself is unreachable at the moment of the audit write,
    this logs that locally and moves on instead of raising past an
    already-successful (or already-handled-failure) response."""
    try:
        with get_session() as session:
            record_audit_event(session, **kwargs)
    except Exception:
        log.exception("Failed to record audit event (action=%s)", kwargs.get("action"))


# "ddi" is not an importable module, so Flask cannot derive a root path from
# it and falls back to the current working directory — the bundled frontend
# under /static/ then only resolved when the process happened to start inside
# ddi_rag/ (as `gunicorn --chdir ddi_rag` does), and 404ed every JS/CSS asset
# from anywhere else. Anchoring the folder to this file removes that
# dependency on where the server was launched from.
flask_app = Flask("ddi", static_folder=str(Path(__file__).resolve().parent / "static"))
# Restricted to known origins (config.ALLOWED_ORIGINS) rather than the
# previous default of allowing any site — see config.py's comment. Lower
# severity than it sounds (JWT bearer tokens in headers, not cookies, so
# not classically CSRF-exploitable) but still a real gap: unrestricted CORS
# lets any third-party page issue authenticated fetches on a signed-in
# user's behalf, and lets any site relay traffic through the public,
# unauthenticated self-check endpoint.
CORS(flask_app, origins=ALLOWED_ORIGINS)
limiter.init_app(flask_app)
configure_jwt(flask_app)
flask_app.register_blueprint(clinical_bp)
flask_app.register_blueprint(public_bp)

# Runs at import time, not just under `python app.py` — a production WSGI
# server (gunicorn) imports this module directly and never executes the
# `if __name__ == "__main__":` block below, so init_db() has to happen
# here to actually run in a real deployment. create_all() is idempotent —
# safe to call on every worker boot, including against an already-
# populated database; it only creates tables that don't exist yet.
init_db()

# Same reasoning as init_db() above: must run at import time so gunicorn
# workers have the drug-name lookup table built before serving requests,
# not only under `python app.py`. See prescription_parsing.py's docstring
# for why this call matters — it used to exist but never actually run.
init_lookups()


# ── Flask error handler ───────────────────────────────────────────────────────
# Catches every exception that reaches Flask without an app.py/route-level
# handler already dealing with it. HTTPException (404/405/etc., including
# Werkzeug's own routing errors) carries a description that's already
# written for a client to see, so that's returned as-is. Anything else is
# an unexpected failure — logged in full server-side via log.exception, but
# the client only ever gets a generic message. Returning str(exception)
# here used to leak internal detail (DB errors, file paths, library
# internals) to any caller, including unauthenticated ones — the same class
# of leak the guest self-check/explain routes were already fixed against
# (see docs/HAZARD_REGISTER.md H17), just not closed at this app-wide level.
@flask_app.errorhandler(Exception)
def handle_exception(e):
    if isinstance(e, HTTPException):
        return {"error": e.description}, e.code
    log.exception("Unhandled exception")
    return {
        "error": "internal_error",
        "message": "Something went wrong processing this request. Please try again.",
    }, 500


# ── Routes ────────────────────────────────────────────────────────────────────
@flask_app.route("/api/health")
@limiter.exempt
def health():
    """Shallow liveness check — this is render.yaml's healthCheckPath, so
    it must never depend on the database: a transient DB blip shouldn't
    make the hosting platform decide the whole process is dead and
    restart it. See /api/health/deep for an actual dependency check."""
    return {"status": "ok"}, 200


@flask_app.route("/api/health/deep")
@limiter.exempt
def health_deep():
    """Checks the database is actually reachable, not just that the Flask
    process is up — not used as the platform's restart-trigger health
    check (see health() above for why), this is for manual/monitoring use
    to distinguish "the app is up but can't reach Postgres" from "the app
    itself is down"."""
    checks = {}
    try:
        with get_session() as session:
            session.execute(text("SELECT 1"))
        checks["database"] = "ok"
    except Exception:
        # Detail stays in the server log: this endpoint needs no login, and
        # database errors can name hosts, users and file paths.
        log.exception("Deep health check: database unreachable")
        checks["database"] = "unreachable"

    checks["self_check_kill_switch"] = "disabled" if KILL_SWITCH_SELF_CHECK else "active"
    checks["explain_kill_switch"] = "disabled" if KILL_SWITCH_EXPLAIN else "active"

    overall_ok = checks["database"] == "ok"
    return {"status": "ok" if overall_ok else "degraded", "checks": checks}, 200 if overall_ok else 503


@flask_app.route("/patient")
def patient_app():
    """Serve the built React patient portal, with a legacy development fallback."""
    static_dir = Path(__file__).resolve().parent / "static"
    portal = "patient-app" if (static_dir / "patient-app" / "index.html").exists() else "patient"
    return send_from_directory(static_dir / portal, "index.html")


@flask_app.route("/clinical")
def clinical_app():
    """Serves the pharmacist/prescriber-facing single-page app (static HTML,
    no build step) — a review/testing console for the deterministic rule
    engine and constrained explanation answers, and the professional
    workflow. Not the hospital production boundary (see mcp_server.py's
    docstring for the analogous caveat on that interface)."""
    return send_from_directory(Path(__file__).resolve().parent / "static" / "clinical", "index.html")


@flask_app.route("/v1/organizations", methods=["GET"])
def list_organizations():
    """Public directory of organization names only (no other fields) — lets
    a signup form offer a "choose your hospital" picker instead of requiring
    a raw organization_id UUID from a new patient."""
    from models import Organization
    with get_session() as session:
        orgs = session.query(Organization).order_by(Organization.name).all()
        return {
            "organizations": [{"id": o.id, "name": o.name} for o in orgs],
            # Lets the signup form say it is closed before anyone types a name.
            "registration_open": not PROTOTYPE_MODE,
        }, 200


@flask_app.route("/api/auth/register", methods=["POST"])
def register():
    # Self-registration stores a real name against a Patient record, so it is
    # closed while the system is a prototype. Refused before the body is read:
    # nothing submitted here is stored or audited.
    if PROTOTYPE_MODE:
        return {
            "error": "registration_closed",
            "message": "Sign-up is turned off while this app is a prototype. "
                       "Please don't enter real personal information.",
        }, 403
    payload = request.get_json(force=True, silent=True) or {}
    email = safe_str(payload.get("email", ""))
    try:
        user = register_user(
            email           = email,
            password        = str(payload.get("password", "")),
            organization_id = safe_str(payload.get("organization_id", "")),
            full_name       = safe_str(payload.get("full_name", "")),
            first_name      = safe_str(payload.get("first_name", "")),
            last_name       = safe_str(payload.get("last_name", "")),
        )
        _try_audit(
            action="auth.register_success", subject_type="user", subject_id=user["id"],
            actor_user_id=user["id"], after={"email": email, "client_ip": request.remote_addr},
        )
        return {"user": user}, 201
    except ValueError as exc:
        _try_audit(
            action="auth.register_failed", subject_type="user", subject_id=str(uuid.uuid4()),
            after={"email": email, "reason": str(exc), "client_ip": request.remote_addr},
        )
        return {"error": str(exc)}, 400


@flask_app.route("/api/auth/login", methods=["POST"])
@limiter.limit("10 per minute")  # tighter than the app default — this is the
# one endpoint where the threat model is brute-force/credential-stuffing,
# not just quota exhaustion, so it gets its own stricter cap.
def login():
    payload = request.get_json(force=True, silent=True) or {}
    email = safe_str(payload.get("email", ""))
    try:
        result = authenticate_user(
            email    = email,
            password = str(payload.get("password", "")),
        )
        _try_audit(
            action="auth.login_success", subject_type="user", subject_id=result["user"]["id"],
            actor_user_id=result["user"]["id"],
            after={"email": email, "client_ip": request.remote_addr},
        )
        return result, 200
    except ValueError as exc:
        # Deliberately no subject_id tied to a real user here — matching
        # authenticate_user()'s own "Invalid email or password" (never
        # "no such user" vs "wrong password") so the audit trail can't be
        # used to enumerate which emails have accounts either.
        _try_audit(
            action="auth.login_failed", subject_type="user", subject_id=str(uuid.uuid4()),
            after={"email": email, "reason": str(exc), "client_ip": request.remote_addr},
        )
        return {"error": str(exc)}, 401


@flask_app.route("/api/query", methods=["POST"])
@jwt_required(optional=True)
def query_api():
    payload      = request.get_json(force=True, silent=True) or {}
    prescription = safe_str(payload.get("prescription", "")).strip()
    top_k        = min(int(payload.get("top_k", DEFAULT_TOP_K)), MAX_TOP_K)

    if not prescription:
        return {"error": "prescription field is required"}, 400
    if len(prescription) > MAX_PRESCRIPTION_LEN:
        return {"error": f"prescription must be <= {MAX_PRESCRIPTION_LEN} chars"}, 400

    try:
        detected = parse_prescription(prescription)
    except Exception:
        log.exception("parse_prescription failed")
        detected = []

    results = []
    for drug in (detected if detected else [None]):
        try:
            res = answer_ddi(drug_name=drug, top_k=top_k)
            results.append({
                "drug"   : safe_str(drug or prescription),
                "answer" : res["answer"],
                "sources": res["sources"],
            })
        except Exception:
            # Logged in full server-side; the client only gets a generic
            # message — str(exc) here used to go straight into a field the
            # caller reads as the answer, which could leak internal detail
            # (same class of leak as handle_exception() above).
            log.exception("Processing failed for drug=%s", drug)
            results.append({
                "drug"   : safe_str(drug or prescription),
                "answer" : "Something went wrong processing this medication. Please try again.",
                "sources": [],
            })

    return {"detected_drugs": detected, "results": results}, 200


# ── Professional workflow (section 7: /v1/safety-cases, /v1/interventions) ──
# Tenant scoping: every route resolves the case's organization_id and
# rejects with 403 if it doesn't match the caller's own organization_id.
# Role-gated actions (e.g. only pharmacists may assess findings) are Phase 6
# RBAC work and not implemented here — this only enforces tenant boundaries.

# Priority order for picking a single "worst" severity to badge a case with
# in list views. UNKNOWN ranks above CAUTION/INFORMATIONAL deliberately —
# per the architecture doc, missing/conflicting evidence is never treated
# as lower-priority than a known-mild finding, only below an actually
# confirmed MAJOR/CRITICAL signal.
_SEVERITY_RANK = {
    Severity.CRITICAL: 4, Severity.MAJOR: 3, Severity.UNKNOWN: 2,
    Severity.CAUTION: 1, Severity.INFORMATIONAL: 0,
}


def _max_severity(findings) -> str | None:
    if not findings:
        return None
    return max(findings, key=lambda f: _SEVERITY_RANK[f.severity]).severity.value


# Role groups for authz.authorized_case()/require_role() calls below — named
# by what the action actually is, not by which endpoint uses them, so the
# intent reads clearly at each call site.
CLINICAL_STAFF     = (UserRole.PHARMACIST, UserRole.PRESCRIBER, UserRole.SAFETY_OFFICER)
PHARMACIST_REVIEW  = (UserRole.PHARMACIST, UserRole.SAFETY_OFFICER)
PRESCRIBER_ONLY    = (UserRole.PRESCRIBER,)


@flask_app.route("/v1/safety-cases/queue", methods=["GET"])
@jwt_required()
def safety_case_queue():
    """
    Batched to a fixed number of queries regardless of queue size — this
    used to run 4 queries per case (prescription, medication, patient,
    findings) in a Python loop, so a 50-case queue meant ~200 round trips.
    Now: 1 (pharmacist_queue) + up to 4 batched IN-queries, total, no
    matter how many cases are in the queue.
    """
    with get_session() as session:
        user, error = get_caller(session, get_jwt_identity())
        if error:
            return error
        role_error = require_role(user, CLINICAL_STAFF)
        if role_error:
            return role_error
        cases = pharmacist_queue(session, user.organization_id)
        if not cases:
            return {"cases": []}, 200

        case_ids = [c.id for c in cases]
        prescription_ids = [c.prescription_id for c in cases]

        prescriptions = {
            p.id: p for p in
            session.query(Prescription).filter(Prescription.id.in_(prescription_ids))
        }
        medication_ids = [p.medication_id for p in prescriptions.values()]
        patient_ids = [p.patient_id for p in prescriptions.values()]

        medications = {
            m.id: m for m in session.query(Medication).filter(Medication.id.in_(medication_ids))
        } if medication_ids else {}
        patients = {
            p.id: p for p in session.query(Patient).filter(Patient.id.in_(patient_ids))
        } if patient_ids else {}

        findings_by_case: Dict[str, list] = {}
        for f in session.query(Finding).filter(Finding.case_id.in_(case_ids)):
            findings_by_case.setdefault(f.case_id, []).append(f)

        result = []
        for c in cases:
            prescription = prescriptions.get(c.prescription_id)
            medication = medications.get(prescription.medication_id) if prescription else None
            patient = patients.get(prescription.patient_id) if prescription else None
            findings = findings_by_case.get(c.id, [])
            result.append({
                "id": c.id, "state": c.state.value,
                "created_at": c.created_at.isoformat() if c.created_at else None,
                "patient_name": f"{patient.first_name} {patient.last_name}" if patient else None,
                "medication": medication.display_name if medication else None,
                "finding_count": len(findings),
                "max_severity": _max_severity(findings),
            })
        return {"cases": result}, 200


@flask_app.route("/v1/safety-cases/<case_id>/timeline", methods=["GET"])
@jwt_required()
def safety_case_timeline(case_id):
    with get_session() as session:
        case, error = authorized_case(session, case_id, get_jwt_identity(), CLINICAL_STAFF)
        if error:
            return error
        timeline = case_timeline(session, case)
        return {"timeline": [
            {**e, "timestamp": e["timestamp"].isoformat() if e["timestamp"] else None}
            for e in timeline
        ]}, 200


@flask_app.route("/v1/safety-cases/<case_id>/findings/assess", methods=["POST"])
@jwt_required()
def assess_case_findings(case_id):
    payload = request.get_json(force=True, silent=True) or {}
    actor_id = get_jwt_identity()
    try:
        decisions = {
            safe_str(fid): ReviewStatus(status)
            for fid, status in (payload.get("decisions") or {}).items()
        }
    except ValueError as exc:
        return {"error": f"invalid review_status: {safe_str(exc)}"}, 400
    reasons = {safe_str(fid): safe_str(reason) for fid, reason in (payload.get("reasons") or {}).items()}

    with get_session() as session:
        case, error = authorized_case(session, case_id, actor_id, PHARMACIST_REVIEW)
        if error:
            return error
        try:
            next_state = assess_findings_and_route(
                session, case, decisions, actor_user_id=actor_id, reasons=reasons,
            )
        except ValueError as exc:
            return {"error": safe_str(exc)}, 400
        return {"case_id": case.id, "state": next_state.value}, 200


@flask_app.route("/v1/interventions", methods=["POST"])
@jwt_required()
def create_intervention_route():
    payload = request.get_json(force=True, silent=True) or {}
    actor_id = get_jwt_identity()
    try:
        urgency = Severity(payload.get("urgency", "caution"))
    except ValueError:
        return {"error": "invalid urgency"}, 400

    with get_session() as session:
        case, error = authorized_case(session, safe_str(payload.get("case_id", "")), actor_id, PHARMACIST_REVIEW)
        if error:
            return error
        intervention = create_intervention(
            session, case,
            created_by_user_id=actor_id,
            target_prescriber_id=safe_str(payload.get("target_prescriber_id", "")),
            question_or_recommendation=safe_str(payload.get("question_or_recommendation", "")),
            finding_id=payload.get("finding_id"),
            urgency=urgency,
        )
        return {"intervention_id": intervention.id}, 201


@flask_app.route("/v1/interventions/<intervention_id>/response", methods=["POST"])
@jwt_required()
def respond_to_intervention(intervention_id):
    payload = request.get_json(force=True, silent=True) or {}
    actor_id = get_jwt_identity()
    try:
        decision = PrescriberDecision(payload.get("decision", ""))
    except ValueError:
        return {"error": "invalid decision"}, 400

    with get_session() as session:
        intervention = session.get(Intervention, intervention_id)
        if not intervention:
            return {"error": "not found"}, 404
        case, error = authorized_case(session, intervention.case_id, actor_id, PRESCRIBER_ONLY)
        if error:
            return error
        try:
            record_prescriber_response(
                session, case, intervention,
                responder_user_id=actor_id, decision=decision,
                rationale=safe_str(payload.get("rationale", "")),
                monitoring_plan=safe_str(payload.get("monitoring_plan", "")),
            )
        except ValueError as exc:
            return {"error": safe_str(exc)}, 400
        return {"case_id": case.id, "state": case.state.value}, 200


@flask_app.route("/v1/my/cases", methods=["GET"])
@jwt_required()
def my_cases():
    """
    A patient's own safety cases, scoped strictly to the Patient record
    linked to the calling account — never another patient's data. Returns
    only case state, the medication involved, and any approved patient
    communication text — never raw Finding severity/evidence, which is
    professional-facing.
    """
    with get_session() as session:
        user, error = get_caller(session, get_jwt_identity())
        if error:
            return error
        role_error = require_role(user, (UserRole.PATIENT,))
        if role_error:
            return role_error
        patient = session.query(Patient).filter_by(user_id=user.id).first()
        if not patient:
            return {"error": "no patient record linked to this account"}, 404

        rows = (
            session.query(SafetyCase, Prescription, Medication)
            .join(Prescription, SafetyCase.prescription_id == Prescription.id)
            .join(Medication, Prescription.medication_id == Medication.id)
            .filter(Prescription.patient_id == patient.id)
            .order_by(SafetyCase.created_at.desc())
            .all()
        )
        if not rows:
            return {"cases": []}, 200

        # Batched: previously ran 2 queries per case (communications,
        # findings) in a Python loop. Now 2 queries total, independent of
        # how many cases the patient has.
        case_ids = [case.id for case, _, _ in rows]

        comms_by_case: Dict[str, list] = {}
        for c in (
            session.query(PatientCommunication)
            .filter(PatientCommunication.case_id.in_(case_ids))
            .order_by(PatientCommunication.created_at.desc())
        ):
            comms_by_case.setdefault(c.case_id, []).append(c)

        findings_by_case: Dict[str, list] = {}
        for f in session.query(Finding).filter(Finding.case_id.in_(case_ids)):
            findings_by_case.setdefault(f.case_id, []).append(f)

        cases = []
        for case, prescription, medication in rows:
            comms = comms_by_case.get(case.id, [])
            # Deliberately coarse: has_findings is a plain yes/no, and
            # interaction_review is only "pending" vs "reviewed" — never
            # severity, type, or the underlying rule/evidence, which stay
            # professional-facing (see this function's docstring).
            # "pending" = at least one finding's underlying candidate rule
            # is still DRAFT/unapproved (type UNKNOWN is exactly that
            # signal — see services/clinical_rules.py:evaluate_ddi_pairs).
            # This is deliberately independent of the case's own workflow
            # state: a case can be fully dispensed and CLOSED while the
            # interaction data behind it is still an unreviewed candidate
            # — those are two different facts, not one.
            findings = findings_by_case.get(case.id, [])
            has_findings = bool(findings)
            interaction_review = (
                None if not findings else
                "pending" if any(f.type == FindingType.UNKNOWN for f in findings) else
                "reviewed"
            )
            cases.append({
                "case_id": case.id,
                "state": case.state.value,
                "medication": medication.display_name,
                "created_at": case.created_at.isoformat() if case.created_at else None,
                "has_findings": has_findings,
                "interaction_review": interaction_review,
                "communications": [
                    {
                        "explanation": c.approved_explanation,
                        "delivered_at": c.delivered_at.isoformat() if c.delivered_at else None,
                    }
                    for c in comms
                ],
            })
        return {"cases": cases}, 200


if __name__ == "__main__":
    # init_db() already ran at import time above — this block is now only
    # the local-dev entry point (`python app.py`); gunicorn never reaches it.
    flask_app.run(host="0.0.0.0", port=PORT, use_reloader=False, debug=False)

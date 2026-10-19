import gzip
import hashlib
import json
import os
import sys
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

BACKEND_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND_ROOT / "src"))

from api_app.services import (
    ClaimService,
    DualIngestionStore,
    IngestionService,
    IngestionStore,
)
from audit.logger import AuditLogger
from audit.store import AuditStore
from db.models import (
    Claim,
    EvalPerRule,
    EvalRun,
    Explanation,
    Finding,
    InvitationEmailOutbox,
    ReviewCase,
    RulesetVersion,
    User,
    UserInvitation,
    UserRole,
    ValidationRun,
)
from db.evaluation import run_split_evaluation
from db.pg_ingestion_store import (
    IngestionConflictError,
    IngestionStoreError,
    PgIngestionStore,
)
from audit.pg_store import PostgresAuditStore
from evaluate import score
from argon2 import PasswordHasher
from rule_engine.engine_core import baseline, config as load_rules_config, load_jsonl
from rule_engine.ruleset_hash import ruleset_hash


@pytest.fixture(scope="module")
def postgres_engine():
    database_url = os.getenv("TEST_DATABASE_URL")
    if not database_url:
        pytest.skip("Set TEST_DATABASE_URL to a disposable database migrated through 0005.")
    engine = create_engine(database_url, pool_pre_ping=True)
    if engine.url.database == "claimguard":
        engine.dispose()
        pytest.fail("TEST_DATABASE_URL must not target the main claimguard database.")
    yield engine
    engine.dispose()


def test_postgres_ingestion_persists_and_rebuilds_response(postgres_engine):
    store = PgIngestionStore(postgres_engine)
    first_claim, second_claim = (
        deepcopy(load_jsonl(BACKEND_ROOT / "data" / "development" / "claims.jsonl")[0])
        for _ in range(2)
    )
    suffix = uuid4().hex[:12]
    first_claim.update(claim_id=f"PG-{suffix}-1", invoice_number=f"PG-INV-{suffix}-1")
    second_claim.update(claim_id=f"PG-{suffix}-2", invoice_number=f"PG-INV-{suffix}-2")
    first_result = {
        "claim_id": first_claim["claim_id"],
        "rule_id": "R001",
        "rule_version": "1.0.0",
        "status": "FAIL",
        "severity": "high",
        "affected_line_ids": ["L1"],
        "evidence": [{"path": "/claim_id", "value": first_claim["claim_id"]}],
        "rule_source": "test",
        "explanation": "A finding requiring review.",
        "corrective_action": "Review the claim.",
        "confidence": 0.75,
        "confidence_kind": "test",
        "requires_human_review": True,
        "method": "deterministic",
        "review_status": "unreviewed",
    }
    second_result = {
        **first_result,
        "claim_id": second_claim["claim_id"],
        "status": "PASS",
        "severity": "low",
        "affected_line_ids": [],
        "evidence": [],
        "explanation": "",
        "corrective_action": "",
        "confidence": 1.0,
        "requires_human_review": False,
    }
    fingerprint = f"jsonl:pg-ingestion-{suffix}"
    response = {
        "claims": [first_claim, second_claim],
        "evaluations": {
            first_claim["claim_id"]: [first_result],
            second_claim["claim_id"]: [second_result],
        },
        "rejected": [{"index": 3, "reason": "PARSE_ERROR", "findings": []}],
        "fhir_findings": [],
        "authorization_warning": None,
        "warnings": [],
        "_evaluation_ids": {
            first_claim["claim_id"]: str(uuid4()),
            second_claim["claim_id"]: str(uuid4()),
        },
    }

    saved = store.save(fingerprint, response)
    rebuilt = store.build_response(saved["batch_id"])
    assert rebuilt == saved
    assert rebuilt["claims"] == [first_claim, second_claim]
    assert rebuilt["evaluations"] == {
        first_claim["claim_id"]: [first_result],
        second_claim["claim_id"]: [second_result],
    }
    assert rebuilt["rejected"] == response["rejected"]
    assert rebuilt["fhir_findings"] == []
    assert rebuilt["authorization_warning"] is None
    assert rebuilt["warnings"] == []
    assert store.get_cached(fingerprint) == saved
    assert store.claim(first_claim["claim_id"])["claim"] == first_claim
    assert any(run["run_id"] == saved["batch_id"] for run in store.runs())
    assert first_claim["claim_id"] in {
        claim["claim_id"] for claim in store.latest()["claims"]
    }
    with postgres_engine.connect() as connection:
        assert connection.scalar(
            select(Claim.payload_hash).where(Claim.claim_id == first_claim["claim_id"])
        )
        assert connection.scalar(
            select(ValidationRun.id).where(
                ValidationRun.id
                == UUID(response["_evaluation_ids"][first_claim["claim_id"]])
            )
        )
        assert connection.scalar(
            select(Finding.id).where(
                Finding.claim_id == first_claim["claim_id"],
                Finding.rule_id == "R001",
            )
        )
        review_case = connection.execute(
            select(ReviewCase.priority, ReviewCase.escalation_reasons).where(
                ReviewCase.claim_id == first_claim["claim_id"]
            )
        ).one()
        assert review_case.priority == 1
        assert "high_severity" in review_case.escalation_reasons

    with postgres_engine.connect() as connection:
        active_ruleset_hash = connection.execute(
            select(RulesetVersion.content_hash).where(
                RulesetVersion.is_active.is_(True)
            )
        ).scalar_one()
    assert active_ruleset_hash == ruleset_hash(load_rules_config(BACKEND_ROOT))
    finding_hash = hashlib.sha256(
        json.dumps(
            first_result,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
    ).hexdigest()
    store.save_explanation(
        claim_id=first_claim["claim_id"],
        rule_id="R001",
        input_hash=finding_hash,
        provider="test-provider",
        claim=first_claim,
        finding_data=first_result,
        ruleset_hash=active_ruleset_hash,
        explanation={
            "explanation": "Persisted explanation",
            "recommendation": "Review this claim",
            "cited_evidence_paths": ["/claim_id"],
            "fallback_used": False,
            "assessment": {},
        },
        audit_idx=1,
    )
    with postgres_engine.connect() as connection:
        explanation = connection.execute(
            select(Explanation.explanation, Explanation.audit_idx).where(
                Explanation.input_hash == finding_hash
            )
        ).one()
    assert explanation == ("Persisted explanation", 1)

    reviewer_id = uuid4()
    with Session(postgres_engine) as session, session.begin():
        session.add(
            User(
                id=reviewer_id,
                email=f"reviewer-{suffix}@example.test",
                display_name="PostgreSQL review test",
                password_hash="not-a-real-password-hash",
                role=UserRole.reviewer,
                is_active=True,
                failed_logins=0,
            )
        )
    decision = {
        "actor": str(reviewer_id),
        "claim_id": first_claim["claim_id"],
        "rule_id": "R001",
        "action": "confirm_issue",
        "reason": "The persisted test finding was confirmed.",
        "created_at": datetime.now(timezone.utc),
        "original_status": "FAIL",
    }
    store.validate_review(decision)
    audit_entry = AuditLogger(PostgresAuditStore(postgres_engine)).log_human_decision(
        decision
    )
    store.record_review(decision, audit_entry.index)
    reconciliation = store.reconcile_reviews()
    assert all(
        row["audit_idx"] != audit_entry.index
        for row in reconciliation["decisions_without_matching_audit"]
    )
    assert all(
        row["audit_idx"] != audit_entry.index
        for row in reconciliation["human_decisions_without_matching_row"]
    )
    with postgres_engine.connect() as connection:
        case_status = connection.scalar(
            select(ReviewCase.status).where(
                ReviewCase.claim_id == first_claim["claim_id"]
            )
        )
    assert case_status == "decided"

    conflicting_claim = deepcopy(first_claim)
    conflicting_claim["total_amount"] = "999.99"
    with pytest.raises(IngestionConflictError):
        store.save(
            f"jsonl:pg-ingestion-conflict-{suffix}",
            {
                **response,
                "claims": [conflicting_claim],
                "evaluations": {conflicting_claim["claim_id"]: [first_result]},
                "_evaluation_ids": {conflicting_claim["claim_id"]: str(uuid4())},
            },
        )


def test_postgres_empty_ingestion_store_returns_empty_collection(monkeypatch):
    import db.pg_ingestion_store as pg_store_module

    class EmptyResults:
        def all(self):
            return []

    class EmptySession:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return None

        def scalars(self, _statement):
            return EmptyResults()

    monkeypatch.setattr(pg_store_module, "Session", lambda _engine: EmptySession())
    assert PgIngestionStore(engine=None).latest() == {
        "batch_id": "",
        "claims": [],
        "evaluations": {},
        "rejected": [],
    }


def test_split_dataset_is_read_from_postgres(postgres_engine):
    store = PgIngestionStore(postgres_engine)
    with Session(postgres_engine) as session:
        stored_claim = session.scalar(
            select(Claim.payload)
            .where(Claim.split == "development")
            .order_by(Claim.claim_id)
            .limit(1)
        )
    assert stored_claim is not None
    assert store.get_split_claims("development", limit=1) == [stored_claim]


def test_ruleset_activation_is_versioned_and_keeps_one_active(postgres_engine):
    store = PgIngestionStore(postgres_engine)
    original = store.get_active_ruleset_snapshot()
    original_hash = ruleset_hash(
        {key: original[key] for key in ("rules", "policies", "services")}
    )
    modified = deepcopy(original)
    modified["providers"][0]["version_note"] = "supplemental-only test change"
    assert ruleset_hash(
        {key: modified[key] for key in ("rules", "policies", "services")}
    ) == original_hash

    activated = store.activate_ruleset(
        modified,
        note="Test immutable supplemental snapshot version.",
    )
    assert activated["content_hash"] == original_hash
    assert store.get_active_ruleset_snapshot() == modified
    with postgres_engine.connect() as connection:
        assert connection.scalar(
            select(RulesetVersion.id).where(
                RulesetVersion.id == UUID(activated["id"]),
                RulesetVersion.content == modified,
            )
        )
        active_count = connection.scalar(
            select(func.count())
            .select_from(RulesetVersion)
            .where(RulesetVersion.is_active.is_(True))
        )
    assert active_count == 1

    restored = store.activate_ruleset(
        original,
        note="Restore active ruleset after versioning test.",
    )
    assert restored["content_hash"] == original_hash
    assert store.get_active_ruleset_snapshot() == original


def test_development_dataset_matches_legacy_golden_response(postgres_engine):
    golden_path = BACKEND_ROOT / "tests" / "fixtures" / "ingestion_dev_golden.json.gz"
    with gzip.open(golden_path, "rt", encoding="utf-8") as golden_file:
        golden = json.load(golden_file)

    with TemporaryDirectory() as temporary:
        temp_path = Path(temporary)
        rules_config = load_rules_config(BACKEND_ROOT)
        claim_schema = json.loads(
            (BACKEND_ROOT / "schemas" / "claim.schema.json").read_text(encoding="utf-8")
        )
        claim_service = ClaimService(
            rules_config,
            claim_schema,
            AuditLogger(AuditStore(temp_path / "audit.jsonl")),
        )
        file_store = IngestionStore(temp_path / "ingestion.sqlite3")
        ingestion = IngestionService(claim_service, BACKEND_ROOT, file_store)
        source_text = (
            BACKEND_ROOT / "data" / "development" / "claims.jsonl"
        ).read_text(encoding="utf-8")
        raw_response = ingestion._ingest_jsonl(source_text)

    saved = PgIngestionStore(postgres_engine).save(
        "dataset:development:golden-master-v1",
        raw_response,
    )
    saved.pop("batch_id")
    assert saved == golden


def test_dual_store_writes_both_and_returns_legacy_response():
    class Store:
        def __init__(self, batch_id):
            self.batch_id = batch_id
            self.calls = []
            self.cached = None

        def save(self, fingerprint, response):
            self.calls.append("save")
            self.cached = {**response, "batch_id": self.batch_id}
            return deepcopy(self.cached)

        def get_cached(self, fingerprint):
            self.calls.append("get_cached")
            return deepcopy(self.cached)

    legacy = Store("legacy-id")
    postgres = Store("postgres-id")
    dual = DualIngestionStore(legacy, postgres)
    response = {"claims": [], "evaluations": {}, "rejected": []}

    saved = dual.save("jsonl:dual-test", response)
    assert saved == {**response, "batch_id": "legacy-id"}
    assert postgres.calls == ["save"]
    assert legacy.calls == ["save"]
    assert dual.get_cached("jsonl:dual-test") == saved
    assert legacy.calls[-1] == "get_cached"
    assert postgres.calls[-1] == "get_cached"

    postgres.cached["rejected"] = [{"reason": "parity mismatch"}]
    with pytest.raises(IngestionStoreError, match="parity check failed"):
        dual.get_cached("jsonl:dual-test")


def test_postgres_evaluation_persists_sql_metrics_matching_scorer(postgres_engine):
    store = PgIngestionStore(postgres_engine)
    claims_rows = load_jsonl(BACKEND_ROOT / "data" / "development" / "claims.jsonl")
    gold_rows = load_jsonl(
        BACKEND_ROOT / "data" / "development" / "expected_results.jsonl"
    )
    claims = {claim["claim_id"]: claim for claim in claims_rows}
    rules = store.get_active_engine_rules()
    predicted = [
        result for claim in claims_rows for result in baseline(claim, rules)
    ]
    baseline_metrics = score(gold_rows, predicted, claims)

    result = run_split_evaluation(postgres_engine, "development", BACKEND_ROOT)
    expected_macro_f1 = sum(
        row["issue_f1"] or 0 for row in baseline_metrics["by_rule"].values()
    ) / len(baseline_metrics["by_rule"])
    expected_fpr = baseline_metrics["overall"]["false_alarm_rate"]

    eval_id = UUID(result["eval_run_id"])
    validation_run_id = UUID(result["validation_run_id"])
    with Session(postgres_engine) as session:
        eval_run = session.get(EvalRun, eval_id)
        validation_run = session.get(ValidationRun, validation_run_id)
        per_rule = session.scalars(
            select(EvalPerRule).where(EvalPerRule.eval_run_id == eval_id)
        ).all()
        finding_count = session.scalar(
            select(func.count()).select_from(Finding).where(
                Finding.run_id == validation_run_id
            )
        )

    assert eval_run is not None
    assert validation_run is not None
    assert result["claim_count"] == validation_run.claim_count == len(claims_rows)
    assert finding_count == len(predicted)
    assert len(per_rule) == 15
    assert float(eval_run.macro_f1) == pytest.approx(expected_macro_f1, abs=0.00001)
    assert float(eval_run.false_positive_rate) == pytest.approx(
        expected_fpr, abs=0.00001
    )
    assert eval_run.latency_p50_ms >= 0
    assert eval_run.latency_p95_ms >= eval_run.latency_p50_ms


def test_admin_config_route_activates_immutable_postgres_version(
    postgres_engine, monkeypatch
):
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import sessionmaker

    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    monkeypatch.setenv("CLAIMGUARD_INGESTION_STORE", "postgres")
    secret = "test-config-route-secret-with-at-least-32-bytes"
    monkeypatch.setenv("JWT_SECRET", secret)

    from api_app.main import create_app
    from auth.deps import create_access_token
    import db.session

    monkeypatch.setattr(db.session, "engine", postgres_engine)
    monkeypatch.setattr(
        db.session,
        "SessionLocal",
        sessionmaker(postgres_engine, expire_on_commit=False),
    )

    admin_id = uuid4()
    admin_email = f"rules-admin-{admin_id.hex}@example.test"
    with Session(postgres_engine) as session, session.begin():
        session.add(
            User(
                id=admin_id,
                email=admin_email,
                display_name="Ruleset Test Admin",
                password_hash="test-only",
                role=UserRole.admin,
                is_active=True,
            )
        )
    store = PgIngestionStore(postgres_engine)
    original_snapshot = store.get_active_ruleset_snapshot()
    changed_services = deepcopy(original_snapshot["services"])
    service_code = next(iter(changed_services))
    changed_services[service_code]["description"] += " config route test"

    with TemporaryDirectory() as temp_dir:
        app = create_app(
            audit_log_path=Path(temp_dir) / "audit.jsonl",
            audit_store_mode="postgres",
        )
        try:
            with TestClient(app) as client:
                client.headers["Authorization"] = (
                    f"Bearer {create_access_token(admin_id, secret=secret)}"
                )
                response = client.post(
                    "/api/v1/config/services.json",
                    json=changed_services,
                )
                assert response.status_code == 200, response.text
                version_id = UUID(response.json()["ruleset_id"])
                active_snapshot = store.get_active_ruleset_snapshot()
                assert active_snapshot["services"] == changed_services
                with Session(postgres_engine) as session:
                    version = session.get(RulesetVersion, version_id)
                    assert version is not None and version.is_active
                    assert version.content["services"] == changed_services
                    assert (
                        session.scalar(
                            select(func.count())
                            .select_from(RulesetVersion)
                            .where(RulesetVersion.is_active.is_(True))
                        )
                        == 1
                    )
                restored = client.post(
                    "/api/v1/config/services.json",
                    json=original_snapshot["services"],
                )
                assert restored.status_code == 200, restored.text
                assert (
                    store.get_active_ruleset_snapshot()["services"]
                    == original_snapshot["services"]
                )
        finally:
            store.activate_ruleset(
                original_snapshot, note="Restore ruleset after integration test"
            )
            with Session(postgres_engine) as session, session.begin():
                session.delete(session.get(User, admin_id))


def test_admin_invitation_acceptance_persists_argon2_hash(postgres_engine, monkeypatch):
    from fastapi.testclient import TestClient
    from cryptography.fernet import Fernet

    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    monkeypatch.setenv("CLAIMGUARD_INGESTION_STORE", "postgres")
    monkeypatch.setenv("JWT_SECRET", "test-user-invitation-secret-at-least-32-bytes")
    monkeypatch.setenv("INVITATION_OUTBOX_KEY", Fernet.generate_key().decode("ascii"))

    import db.session
    from api_app.main import create_app
    from auth.deps import create_access_token
    import auth.routes
    import auth.outbox

    monkeypatch.setattr(db.session, "engine", postgres_engine)
    monkeypatch.setattr(
        db.session,
        "SessionLocal",
        sessionmaker(postgres_engine, expire_on_commit=False),
    )

    admin_id = uuid4()
    admin_email = f"user-admin-{admin_id.hex}@example.test"
    with Session(postgres_engine) as session, session.begin():
        session.add(
            User(
                id=admin_id,
                email=admin_email,
                display_name="Invitation Test Admin",
                password_hash="test-only",
                role=UserRole.admin,
                is_active=True,
                email_verified=True,
            )
        )

    created_email = f"new-reviewer-{admin_id.hex}@example.test"
    created_id = None
    invitation_id = None
    delivered_tokens = []
    monkeypatch.setattr(
        auth.outbox,
        "send_invitation_email",
        lambda email, display_name, token: delivered_tokens.append(token),
    )
    with TemporaryDirectory() as temp_dir:
        app = create_app(
            audit_log_path=Path(temp_dir) / "audit.jsonl",
            audit_store_mode="postgres",
            invitation_outbox_worker=False,
        )
        try:
            with TestClient(app) as client:
                admin_token = create_access_token(admin_id)
                client.headers["Authorization"] = f"Bearer {admin_token}"
                response = client.post(
                    "/api/v1/auth/invitations",
                    json={
                        "email": created_email,
                        "display_name": "New PostgreSQL Reviewer",
                    },
                )
                assert response.status_code == 201, response.text
                assert response.json()["role"] == "reviewer"
                assert response.json()["status"] == "pending"
                assert response.json()["email_status"] == "pending"
                assert "token" not in response.json()
                invitation_id = UUID(response.json()["id"])
                with Session(postgres_engine) as session:
                    outbox_entry = session.scalar(
                        select(InvitationEmailOutbox).where(
                            InvitationEmailOutbox.invitation_id == invitation_id
                        )
                    )
                    assert outbox_entry is not None
                    assert outbox_entry.status == "pending"
                    assert outbox_entry.encrypted_token is not None
                    assert delivered_tokens == []

                assert auth.outbox.dispatch_pending_invitation_emails(postgres_engine) == 1
                assert len(delivered_tokens) == 1
                invitation_list = client.get("/api/v1/auth/invitations")
                assert invitation_list.status_code == 200, invitation_list.text
                assert invitation_list.json()["invitations"][0]["email_status"] == "sent"
                with Session(postgres_engine) as session:
                    outbox_entry = session.scalar(
                        select(InvitationEmailOutbox).where(
                            InvitationEmailOutbox.invitation_id == invitation_id
                        )
                    )
                    assert outbox_entry.status == "sent"
                    assert outbox_entry.encrypted_token is None

                unaccepted_login = client.post(
                    "/api/v1/auth/login",
                    data={
                        "username": created_email,
                        "password": "user chosen password",
                    },
                )
                assert unaccepted_login.status_code == 401

                accepted = client.post(
                    "/api/v1/auth/invitations/accept",
                    json={
                        "token": delivered_tokens[0],
                        "display_name": "Reviewer Chosen Name",
                        "password": "user chosen password",
                    },
                )
                assert accepted.status_code == 200, accepted.text
                replayed = client.post(
                    "/api/v1/auth/invitations/accept",
                    json={
                        "token": delivered_tokens[0],
                        "display_name": "Reviewer Chosen Name",
                        "password": "another chosen password",
                    },
                )
                assert replayed.status_code == 400, replayed.text
                login_response = client.post(
                    "/api/v1/auth/login",
                    data={
                        "username": created_email,
                        "password": "user chosen password",
                    },
                )
                assert login_response.status_code == 200, login_response.text
                account_event = client.get("/api/v1/audit/events")
                assert account_event.status_code == 200, account_event.text
                invited_event = next(
                    event
                    for event in account_event.json()["events"]
                    if event["event_type"] == "user_invited"
                )
                assert invited_event["actor"] == str(admin_id)
                assert invited_event["actor_name"] == "Invitation Test Admin (admin)"
                accepted_event = next(
                    event
                    for event in account_event.json()["events"]
                    if event["event_type"] == "user_invitation_accepted"
                )
                assert accepted_event["actor_name"] == (
                    "Reviewer Chosen Name (reviewer)"
                )
                with Session(postgres_engine) as session:
                    created_id = session.scalar(
                        select(User.id).where(User.email == created_email)
                    )
                assert accepted_event["actor"] == str(created_id)

                duplicate = client.post(
                    "/api/v1/auth/invitations",
                    json={
                        "email": created_email.upper(),
                        "display_name": "Duplicate Account",
                    },
                )
                assert duplicate.status_code == 409, duplicate.text

            with Session(postgres_engine) as session:
                created_user = session.scalar(select(User).where(User.email == created_email))
                assert created_user is not None
                created_id = created_user.id
                assert created_user.display_name == "Reviewer Chosen Name"
                assert created_user.role is UserRole.reviewer
                assert created_user.email_verified is True
                assert PasswordHasher().verify(
                    created_user.password_hash, "user chosen password"
                )
        finally:
            with Session(postgres_engine) as session, session.begin():
                if invitation_id is not None:
                    session.delete(session.get(UserInvitation, invitation_id))
                if created_id is not None:
                    session.delete(session.get(User, created_id))
                session.delete(session.get(User, admin_id))


def test_invitation_and_audit_rollback_together_on_audit_failure(
    postgres_engine, monkeypatch
):
    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient

    monkeypatch.setenv("DATABASE_URL", os.environ["TEST_DATABASE_URL"])
    monkeypatch.setenv("CLAIMGUARD_INGESTION_STORE", "postgres")
    monkeypatch.setenv("JWT_SECRET", "test-user-invitation-secret-at-least-32-bytes")
    monkeypatch.setenv("INVITATION_OUTBOX_KEY", Fernet.generate_key().decode("ascii"))

    import db.session
    from api_app.main import create_app
    from auth.deps import create_access_token

    monkeypatch.setattr(db.session, "engine", postgres_engine)
    monkeypatch.setattr(
        db.session,
        "SessionLocal",
        sessionmaker(postgres_engine, expire_on_commit=False),
    )

    admin_id = uuid4()
    invitee_email = f"rollback-invite-{admin_id.hex}@example.test"
    token = uuid4().hex
    invitation_id = uuid4()
    with Session(postgres_engine) as session, session.begin():
        session.add(
            User(
                id=admin_id,
                email=f"rollback-admin-{admin_id.hex}@example.test",
                display_name="Rollback Test Admin",
                password_hash="test-only",
                role=UserRole.admin,
                is_active=True,
                email_verified=True,
            )
        )
        session.add(
            UserInvitation(
                id=invitation_id,
                email=invitee_email,
                display_name="Rollback Invitee",
                role=UserRole.reviewer,
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                invited_by=admin_id,
                created_at=datetime.now(timezone.utc),
                expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
            )
        )

    with TemporaryDirectory() as temp_dir:
        app = create_app(
            audit_log_path=Path(temp_dir) / "audit.jsonl",
            audit_store_mode="postgres",
            invitation_outbox_worker=False,
        )
        try:
            with TestClient(app) as client:
                client.headers["Authorization"] = (
                    f"Bearer {create_access_token(admin_id)}"
                )
                store = app.state.audit_service.logger.store

                def fail_audit(_entries):
                    raise OSError("forced audit storage failure")

                monkeypatch.setattr(store, "append_many", fail_audit)
                accept_response = client.post(
                    "/api/v1/auth/invitations/accept",
                    json={
                        "token": token,
                        "display_name": "Rollback Invitee",
                        "password": "user chosen password",
                    },
                )
                assert accept_response.status_code == 503, accept_response.text

                with Session(postgres_engine) as session:
                    invitation = session.get(UserInvitation, invitation_id)
                    created_user = session.scalar(
                        select(User).where(User.email == invitee_email)
                    )
                    assert invitation.accepted_at is None
                    assert invitation.accepted_user_id is None
                    assert created_user is None

                create_response = client.post(
                    "/api/v1/auth/invitations",
                    headers={
                        "Authorization": f"Bearer {create_access_token(admin_id)}"
                    },
                    json={
                        "email": f"no-audit-{admin_id.hex}@example.test",
                        "display_name": "No Audit Invitee",
                    },
                )
                assert create_response.status_code == 503, create_response.text
                with Session(postgres_engine) as session:
                    assert session.scalar(
                        select(UserInvitation.id).where(
                            UserInvitation.email
                            == f"no-audit-{admin_id.hex}@example.test"
                        )
                    ) is None
                    assert session.scalar(
                        select(InvitationEmailOutbox.id).where(
                            InvitationEmailOutbox.recipient
                            == f"no-audit-{admin_id.hex}@example.test"
                        )
                    ) is None
        finally:
            with Session(postgres_engine) as session, session.begin():
                session.delete(session.get(UserInvitation, invitation_id))
                session.delete(session.get(User, admin_id))

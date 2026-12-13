import os
import uuid
import tempfile
from datetime import datetime, timedelta, timezone
import pytest
from fastapi.testclient import TestClient

import main as main_module
from main import app
from db.job_store import JobStore, job_store
from db.models import Project, Scan, Artifact
from utils.validators import is_valid_uuid4, validate_project_name


@pytest.fixture
def client():
    return TestClient(app)


@pytest.fixture
def isolated_memory_store(monkeypatch):
    """Provides a clean in-memory JobStore patched into main_module for isolated endpoint tests."""
    import routes.assistant as asst_routes
    import services.assistant as asst_services
    import db.job_store as js_mod

    fresh_store = JobStore()
    monkeypatch.setattr(main_module, "job_store", fresh_store)
    monkeypatch.setattr(js_mod, "job_store", fresh_store)
    monkeypatch.setattr(asst_services, "job_store", fresh_store)
    monkeypatch.setattr(main_module, "PUBLIC_DEMO", True)
    return fresh_store


# ==============================================================================
# 1. CORS & X-Visitor-Id Header
# ==============================================================================

def test_cors_allows_x_visitor_id_header(client):
    res = client.options(
        "/api/projects",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "X-Visitor-Id"
        }
    )
    assert res.status_code == 200
    allow_headers = res.headers.get("access-control-allow-headers", "").lower()
    assert "x-visitor-id" in allow_headers


# ==============================================================================
# 2. Visitor Isolation (In-Memory)
# ==============================================================================

def test_visitor_cannot_list_read_or_diff_other_visitor_projects_and_scans(client, isolated_memory_store):
    visitor_a = str(uuid.uuid4())
    visitor_b = str(uuid.uuid4())

    # Create legacy unowned row (visitor_id=None) that must never appear to visitors
    isolated_memory_store.create_full_scan_job(str(uuid.uuid4()), project_name="legacy-proj", visitor_id=None)

    # Visitor A creates a project and two scans
    res_a_proj = client.post(
        "/api/projects",
        json={"name": "shared-name"},
        headers={"X-Visitor-Id": visitor_a}
    )
    assert res_a_proj.status_code == 200
    proj_a_id = res_a_proj.json()["id"]

    scan_a1 = str(uuid.uuid4())
    scan_a2 = str(uuid.uuid4())
    isolated_memory_store.create_full_scan_job(scan_a1, project_name="shared-name", visitor_id=visitor_a)
    isolated_memory_store.complete_full_scan_job(
        scan_a1,
        results=[{"package_name": "pkg-old", "overall_risk": "HIGH"}],
        dependencies={"pkg-old": "1.0.0"},
        ecosystem="npm"
    )
    isolated_memory_store.create_full_scan_job(scan_a2, project_name="shared-name", visitor_id=visitor_a)
    isolated_memory_store.complete_full_scan_job(
        scan_a2,
        results=[{"package_name": "pkg-new", "overall_risk": "CRITICAL"}],
        dependencies={"pkg-new": "1.0.0"},
        ecosystem="npm"
    )

    # Visitor B creates a project with the exact same name & a scan
    res_b_proj = client.post(
        "/api/projects",
        json={"name": "shared-name"},
        headers={"X-Visitor-Id": visitor_b}
    )
    assert res_b_proj.status_code == 200
    proj_b_id = res_b_proj.json()["id"]
    assert proj_a_id != proj_b_id

    scan_b1 = str(uuid.uuid4())
    isolated_memory_store.create_full_scan_job(scan_b1, project_name="shared-name", visitor_id=visitor_b)
    isolated_memory_store.complete_full_scan_job(
        scan_b1,
        results=[{"package_name": "pkg-b", "overall_risk": "LOW"}],
        dependencies={"pkg-b": "1.0.0"},
        ecosystem="npm"
    )

    # Missing X-Visitor-Id -> empty lists & 404 on diff
    assert client.get("/api/projects").json() == []
    assert client.get(f"/api/projects/{proj_a_id}/scans").json() == []
    assert client.get(f"/api/scans/{scan_a1}/diff").status_code == 404

    # Visitor A sees only Visitor A's project & scans
    list_a = client.get("/api/projects", headers={"X-Visitor-Id": visitor_a}).json()
    assert len(list_a) == 1
    assert list_a[0]["id"] == proj_a_id

    scans_a = client.get(f"/api/projects/{proj_a_id}/scans", headers={"X-Visitor-Id": visitor_a}).json()
    assert {s["id"] for s in scans_a} == {scan_a1, scan_a2}

    # Visitor B cannot list Visitor A's project scans by project ID or shared name
    assert client.get(f"/api/projects/{proj_a_id}/scans", headers={"X-Visitor-Id": visitor_b}).json() == []
    scans_b_by_name = client.get("/api/projects/shared-name/scans", headers={"X-Visitor-Id": visitor_b}).json()
    assert {s["id"] for s in scans_b_by_name} == {scan_b1}

    # Visitor B cannot diff Visitor A's scan (returns 404)
    assert client.get(f"/api/scans/{scan_a2}/diff", headers={"X-Visitor-Id": visitor_b}).status_code == 404
    # Visitor A cannot diff Visitor A's scan against Visitor B's scan (returns 404)
    assert client.get(f"/api/scans/{scan_a2}/diff?against={scan_b1}", headers={"X-Visitor-Id": visitor_a}).status_code == 404
    # Visitor A can diff their own scan cleanly
    diff_a = client.get(f"/api/scans/{scan_a2}/diff", headers={"X-Visitor-Id": visitor_a})
    assert diff_a.status_code == 200
    assert diff_a.json()["against_scan_id"] == scan_a1


# ==============================================================================
# 3. UUID4 Enforcement on Job Lookups
# ==============================================================================

def test_job_lookups_require_valid_uuid4(client, isolated_memory_store):
    bad_ids = [
        "1",
        "job-123",
        "not-a-uuid",
        "00000000-0000-1000-8000-000000000000",  # UUID v1, NOT v4
        "../secret"
    ]

    for bad in bad_ids:
        assert client.get(f"/api/full-scan/{bad}").status_code in (400, 404)
        assert client.get(f"/api/sbom/{bad}").status_code in (400, 404)
        assert client.get(f"/api/sbom/{bad}/attestation").status_code in (400, 404)
        if "/" not in bad:
            assert client.get(f"/api/full-scan/{bad}").status_code == 400
            assert client.get(f"/api/sbom/{bad}").status_code == 400
            assert client.get(f"/api/sbom/{bad}/attestation").status_code == 400

        res_asst = client.post(
            "/api/assistant",
            json={
                "job_id": bad,
                "page": "results",
                "messages": [{"role": "user", "content": "Explain this report simply"}]
            }
        )
        assert res_asst.status_code == 400
        assert "UUID4" in res_asst.json()["detail"]

    # Valid UUID4 returns 404 if absent, 200 if present
    valid_missing = str(uuid.uuid4())
    assert client.get(f"/api/full-scan/{valid_missing}").status_code == 404
    assert client.get(f"/api/sbom/{valid_missing}").status_code == 404
    assert client.get(f"/api/sbom/{valid_missing}/attestation").status_code == 404


# ==============================================================================
# 4. Project Name Validation (60 chars, plain text only)
# ==============================================================================

def test_project_name_length_and_plaintext_validation(client, isolated_memory_store):
    visitor = str(uuid.uuid4())
    headers = {"X-Visitor-Id": visitor}

    # Valid 60-char plain text passes
    exact_60 = "a" * 60
    r_ok = client.post("/api/projects", json={"name": exact_60}, headers=headers)
    assert r_ok.status_code == 200
    assert r_ok.json()["name"] == exact_60

    # 61 chars fails
    r_long = client.post("/api/projects", json={"name": "a" * 61}, headers=headers)
    assert r_long.status_code == 400
    assert "60 characters" in r_long.json()["detail"]

    # Non-plain-text (HTML/script/quotes/newlines) fails
    for bad_name in ["<script>alert(1)</script>", "proj&evil", "bad\nline", 'quote"name', "semi;colon"]:
        r_bad = client.post("/api/projects", json={"name": bad_name}, headers=headers)
        assert r_bad.status_code == 400


# ==============================================================================
# 5. Alembic Migration 002, DB-Backed Isolation & 7-Day Retention Purge
# ==============================================================================

def test_db_migration_visitor_isolation_and_retention(client, monkeypatch):
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tf:
        db_path = tf.name

    import db.session as session_module
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    orig_db_url = session_module.DATABASE_URL
    orig_engine = session_module.engine
    orig_session_local = session_module.SessionLocal

    try:
        db_url = f"sqlite:///{db_path}"
        os.environ["DATABASE_URL"] = db_url

        from alembic.config import Config
        from alembic import command
        backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cfg = Config(os.path.join(backend_dir, "alembic.ini"))
        cfg.set_main_option("script_location", os.path.join(backend_dir, "alembic"))
        cfg.set_main_option("sqlalchemy.url", db_url)
        command.upgrade(cfg, "head")

        session_module.DATABASE_URL = db_url
        session_module.engine = create_engine(db_url, connect_args={"check_same_thread": False})
        session_module.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=session_module.engine)

        db_store = JobStore()
        monkeypatch.setattr(main_module, "job_store", db_store)
        monkeypatch.setattr(main_module, "PUBLIC_DEMO", True)

        visitor_a = str(uuid.uuid4())
        visitor_b = str(uuid.uuid4())

        # Insert legacy row with visitor_id=None directly
        with session_module.db_context() as s:
            legacy_proj = Project(id=str(uuid.uuid4()), name="legacy", visitor_id=None)
            s.add(legacy_proj)
            s.flush()
            legacy_scan = Scan(
                id=str(uuid.uuid4()),
                project_id=legacy_proj.id,
                visitor_id=None,
                scan_type="full",
                status="completed"
            )
            s.add(legacy_scan)

        # Visitor A and B create projects via API
        pa = client.post("/api/projects", json={"name": "repo-x"}, headers={"X-Visitor-Id": visitor_a}).json()
        pb = client.post("/api/projects", json={"name": "repo-x"}, headers={"X-Visitor-Id": visitor_b}).json()
        assert pa["id"] != pb["id"]

        # Visitor A cannot see legacy or B's project
        a_list = client.get("/api/projects", headers={"X-Visitor-Id": visitor_a}).json()
        assert [p["id"] for p in a_list] == [pa["id"]]

        # Create one 8-day-old scan+artifact and one 2-day-old scan+artifact
        old_scan_id = str(uuid.uuid4())
        recent_scan_id = str(uuid.uuid4())
        old_dt = datetime.now(timezone.utc) - timedelta(days=8)
        recent_dt = datetime.now(timezone.utc) - timedelta(days=2)

        with session_module.db_context() as s:
            old_scan = Scan(
                id=old_scan_id,
                project_id=pa["id"],
                visitor_id=visitor_a,
                scan_type="full",
                status="completed",
                created_at=old_dt
            )
            recent_scan = Scan(
                id=recent_scan_id,
                project_id=pa["id"],
                visitor_id=visitor_a,
                scan_type="full",
                status="completed",
                created_at=recent_dt
            )
            s.add_all([old_scan, recent_scan])
            s.flush()
            s.add(Artifact(scan_id=old_scan_id, artifact_type="cyclonedx", format="json", content={"old": True}, created_at=old_dt))
            s.add(Artifact(scan_id=recent_scan_id, artifact_type="cyclonedx", format="json", content={"recent": True}, created_at=recent_dt))

        # Run 7-day retention purge
        purge_stats = db_store.purge_old_scans_and_artifacts(retention_days=7)
        assert purge_stats["deleted_scans"] >= 1
        assert purge_stats["deleted_artifacts"] >= 1

        # Old scan and artifact are gone; recent scan and artifact survive
        assert db_store.get_full_scan_job(old_scan_id) is None
        assert db_store.get_artifact(old_scan_id, "cyclonedx") is None
        assert db_store.get_full_scan_job(recent_scan_id) is not None
        assert db_store.get_artifact(recent_scan_id, "cyclonedx") == {"recent": True}

    finally:
        session_module.DATABASE_URL = orig_db_url
        session_module.engine = orig_engine
        session_module.SessionLocal = orig_session_local
        os.environ.pop("DATABASE_URL", None)
        if os.path.exists(db_path):
            try:
                os.remove(db_path)
            except Exception:
                pass

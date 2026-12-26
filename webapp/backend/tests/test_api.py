"""API & security tests for the FastAPI portfolio + authenticated dashboard backend."""

from __future__ import annotations

from fastapi.testclient import TestClient

from webapp.backend import auth as auth_mod
from webapp.backend.main import app


def test_public_portfolio_requires_no_auth_and_leaks_no_private_data(monkeypatch) -> None:
    monkeypatch.delenv("DASHBOARD_ADMIN_PASS", raising=False)
    monkeypatch.delenv("DASHBOARD_ADMIN_PASS_HASH", raising=False)
    client = TestClient(app)

    r_health = client.get("/healthz")
    assert r_health.status_code == 200

    r_pf = client.get("/api/public/portfolio")
    assert r_pf.status_code == 200
    body = r_pf.json()
    assert body["name"] == "Chaitanya Chalapaka"
    assert "MVGR" in body["education"]["institution"]
    assert "2023" in body["education"]["period"]
    # Ensure personal phone / private email never leak publicly.
    import re
    blob = str(body)
    assert not re.search(r"\b\d{10}\b", blob)
    assert "@gmail.com" not in blob.lower()


def test_private_endpoints_require_auth_and_support_login_logout(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("DASHBOARD_ADMIN_USER", "chaitanya")
    monkeypatch.setenv("DASHBOARD_ADMIN_PASS_HASH", auth_mod.hash_password_scrypt("StrongPass!42"))
    monkeypatch.setenv("DASHBOARD_SESSION_SECRET", "test-session-secret-key-1234567890")
    monkeypatch.setenv("DASHBOARD_SYNC_TOKEN", "sync-token-abc")
    client = TestClient(app)

    # Unauthenticated access must fail closed (401).
    assert client.get("/api/dashboard").status_code == 401
    assert client.get("/api/resume/resume_123.docx").status_code == 401
    assert client.post("/api/applications/123/note", json={"note": "hi"}).status_code == 401
    assert client.post("/api/sync", json={"rows": [], "kpis": {}}).status_code == 401

    # Wrong password -> 401.
    bad = client.post("/api/auth/login", json={"username": "chaitanya", "password": "wrong"})
    assert bad.status_code == 401

    # Correct login -> HttpOnly cookie -> protected routes succeed.
    ok = client.post("/api/auth/login", json={"username": "chaitanya", "password": "StrongPass!42"})
    assert ok.status_code == 200
    assert auth_mod.SESSION_COOKIE_NAME in client.cookies

    st = client.get("/api/auth/status").json()
    assert st["authenticated"] is True
    assert st["username"] == "chaitanya"

    dash = client.get("/api/dashboard")
    assert dash.status_code == 200
    assert "kpis" in dash.json()
    assert "charts" in dash.json()

    # Path traversal on resume download must return 404 (not file content).
    assert client.get("/api/resume/..%5Cconfig.json").status_code == 404

    # Logout clears session.
    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/dashboard").status_code == 401


def test_sync_rejects_bad_token_and_auth_fails_closed_when_unconfigured(monkeypatch) -> None:
    monkeypatch.delenv("DASHBOARD_ADMIN_PASS", raising=False)
    monkeypatch.delenv("DASHBOARD_ADMIN_PASS_HASH", raising=False)
    monkeypatch.setattr(auth_mod, "LOCAL_AUTH_FILE", auth_mod.APP_ROOT / "state" / "__does_not_exist__.json")
    monkeypatch.setenv("DASHBOARD_SYNC_TOKEN", "valid-tok")
    client = TestClient(app)

    r_login = client.post("/api/auth/login", json={"username": "x", "password": "y"})
    assert r_login.status_code == 503

    r_sync_bad = client.post(
        "/api/sync",
        json={"rows": [], "kpis": {}},
        headers={"Authorization": "Bearer wrong-tok"},
    )
    assert r_sync_bad.status_code == 401


def test_neon_postgres_mode_reads_and_writes_snapshot_and_overrides(monkeypatch, tmp_path) -> None:
    from webapp.backend import data_store, db as pg_db

    stored: dict[str, object] = {"snapshot": None, "overrides": {}}

    monkeypatch.setattr(data_store, "APP_ROOT", tmp_path)
    monkeypatch.setattr(pg_db, "is_db_configured", lambda: True)
    monkeypatch.setattr(pg_db, "save_snapshot_db", lambda payload: stored.__setitem__("snapshot", payload))
    monkeypatch.setattr(pg_db, "load_snapshot_db", lambda: stored["snapshot"])
    monkeypatch.setattr(pg_db, "load_overrides_db", lambda: stored["overrides"])

    def _save_ov(job_id: str, *, status=None, note=None):
        entry = {"status": status or "", "note": note or "", "updated_at": "2026-12-26T12:00:00+05:30"}
        stored["overrides"][job_id] = entry
        return entry

    monkeypatch.setattr(pg_db, "save_override_db", _save_ov)

    data_store.write_snapshot(
        {
            "generated_at": "2026-12-26 12:00 PM",
            "kpis": {"active_applied": 2, "unique_companies": 2, "confirmed": 1, "replied": 0, "assessment_interview": 0},
            "rows": [{"job_id": "abc1", "company": "Stripe", "title": "SDE 2", "platform": "greenhouse", "status": "DIRECT_MATCH", "timestamp": "2026-12-26T10:00:00+05:30"}],
            "skipped_rows": [],
            "follow_ups": [],
            "recent_runs": [],
        }
    )
    data_store.save_override("abc1", status="INTERVIEW", note="Round 1 scheduled")

    payload = data_store.get_dashboard_payload()
    assert payload["data_source"] == "neon"
    assert payload["rows"][0]["user_status"] == "INTERVIEW"
    assert payload["rows"][0]["user_note"] == "Round 1 scheduled"

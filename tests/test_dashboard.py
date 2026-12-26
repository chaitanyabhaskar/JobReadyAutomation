"""Unit tests for the local HTML dashboard generator and security guards."""

from __future__ import annotations

import base64
import csv
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

from jobtool.core.dashboard import (
    build_dashboard,
    collect_dashboard_data,
    create_dashboard_server,
    resolve_safe_resume_file,
)
from jobtool.core.dashboard_tunnel import (
    ensure_dashboard_auth,
    extract_quick_tunnel_url,
    read_tunnel_state,
    write_tunnel_state,
)
from jobtool.core.models import ApplicationRecord, Status
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout


def test_dashboard_aggregates_status_resume_time_id_and_links(tmp_path: Path) -> None:
    layout = Layout(tmp_path).ensure_dirs()
    tracker = Tracker(layout)

    resume_file = tmp_path / "resume" / "tailored" / "resume_123456.docx"
    resume_file.write_bytes(b"PK\x03\x04fake")

    tracker.write(
        ApplicationRecord(
            job_title="Backend Engineer <script>alert(1)</script>",
            company="Razorpay",
            platform="naukri",
            unique_job_id="123456",
            timestamp="2026-12-23T10:15:00+05:30",
            status=Status.APPLIED,
            resume_reference=str(resume_file),
            resume_fallback=False,
        )
    )
    tracker.write(
        ApplicationRecord(
            job_title="Java Developer",
            company="Oracle",
            platform="naukri",
            unique_job_id="654321",
            timestamp="2026-12-20T15:00:00+05:30",
            status=Status.MANUAL_APPLY,
            resume_reference="",
            resume_fallback=False,
        )
    )

    layout.job_urls_json.write_text(
        json.dumps({"123456": "https://www.naukri.com/job-listings-backend-razorpay-123456"}),
        encoding="utf-8",
    )

    with layout.applied_mail_report_csv.open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "unique_job_id", "company", "job_title", "platform", "applied_at",
                "days_since_apply", "confirmation_found", "last_email_date",
                "last_email_type", "last_email_subject", "email_count", "replied",
                "rejected", "hirer_name", "hirer_email", "hirer_is_human",
                "follow_up_eligible", "follow_up_sent_at", "follow_up_status",
            ]
        )
        w.writerow(
            [
                "123456", "Razorpay", "Backend Engineer", "naukri",
                "2026-12-23T10:15:00+05:30", "0", "true",
                "2026-12-23T10:20:00+05:30", "REPLY", "Next steps", "1", "true",
                "false", "Priya", "priya@razorpay.com", "true", "false", "", "",
            ]
        )

    with (layout.logs_dir / "ats_vetted_jobs.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(
            [
                "found_at", "provider", "category", "company", "job_id",
                "title", "location", "posted_at", "url", "confidence", "reason", "resume_path",
            ]
        )
        w.writerow(
            [
                "2026-12-23T11:28:00+05:30", "ashby", "ai", "Sarvam", "ab_sarvam_1",
                "SDE 2", "Delhi", "2026-12-22T00:00:00+00:00",
                "https://jobs.ashbyhq.com/sarvam/1", "1.00", "AI backend", str(resume_file),
            ]
        )

    data = collect_dashboard_data(layout)
    assert data["kpis"]["active_applied"] == 1
    assert data["kpis"]["manual_apply"] == 1
    assert data["kpis"]["direct_matches"] == 1
    assert data["kpis"]["replied"] == 1

    rp = next(r for r in data["rows"] if r["job_id"] == "123456")
    assert rp["resume_name"] == "resume_123456.docx"
    assert rp["resume_exists"] is True
    assert rp["url"] == "https://www.naukri.com/job-listings-backend-razorpay-123456"
    assert rp["url_exact"] is True
    assert rp["hirer_email"] == "priya@razorpay.com"

    # Fallback URL generated when exact URL not cached
    ora = next(r for r in data["rows"] if r["job_id"] == "654321")
    assert ora["url"] == "https://www.naukri.com/job-listings-654321"
    assert ora["url_exact"] is False

    html_path = build_dashboard(layout)
    assert html_path.is_file()
    html_text = html_path.read_text(encoding="utf-8")
    # Ensure embedded JSON escapes </script> to prevent XSS breakout
    assert "<script>alert(1)</script>" not in html_text
    assert "\\u003cscript\\u003ealert(1)\\u003c/script\\u003e" in html_text
    assert "resume_123456.docx" in html_text
    assert "https://jobs.ashbyhq.com/sarvam/1" in html_text


def test_resolve_safe_resume_file_blocks_traversal(tmp_path: Path) -> None:
    allowed = tmp_path / "resumes"
    allowed.mkdir()
    good = allowed / "resume_1.docx"
    good.write_bytes(b"ok")
    secret = tmp_path / "secret.docx"
    secret.write_bytes(b"nope")

    assert resolve_safe_resume_file("resume_1.docx", [allowed]) == good.resolve()
    assert resolve_safe_resume_file("../secret.docx", [allowed]) is None
    assert resolve_safe_resume_file("resume_1.txt", [allowed]) is None
    assert resolve_safe_resume_file("C:\\Windows\\win.ini", [allowed]) is None


def test_dashboard_basic_auth_protects_all_routes(tmp_path: Path) -> None:
    layout = Layout(tmp_path).ensure_dirs()
    resume_file = tmp_path / "resume" / "tailored" / "resume_999.docx"
    resume_file.write_bytes(b"PK\x03\x04test")

    server = create_dashboard_server(
        layout,
        host="127.0.0.1",
        port=0,
        auth_user="jobtool",
        auth_password="secret-test-password",
    )
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        for route in ("/", "/api/data", "/healthz", "/resume?file=resume_999.docx"):
            url = f"http://127.0.0.1:{port}{route}"
            # Missing auth -> 401
            try:
                urllib.request.urlopen(url, timeout=5)
                raise AssertionError(f"Expected 401 without auth for {route}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 401
                assert exc.headers.get("X-Content-Type-Options") == "nosniff"
                assert exc.headers.get("Cache-Control") == "no-store"

            # Wrong password -> 401
            bad_tok = base64.b64encode(b"jobtool:wrong").decode("ascii")
            req_bad = urllib.request.Request(url, headers={"Authorization": f"Basic {bad_tok}"})
            try:
                urllib.request.urlopen(req_bad, timeout=5)
                raise AssertionError(f"Expected 401 with wrong auth for {route}")
            except urllib.error.HTTPError as exc:
                assert exc.code == 401

            # Valid auth -> 200
            good_tok = base64.b64encode(b"jobtool:secret-test-password").decode("ascii")
            req_ok = urllib.request.Request(url, headers={"Authorization": f"Basic {good_tok}"})
            with urllib.request.urlopen(req_ok, timeout=5) as resp:
                assert resp.status == 200
    finally:
        server.shutdown()
        server.server_close()


def test_tunnel_helpers_extract_url_and_persist_auth_and_state(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("DASHBOARD_AUTH_USER", raising=False)
    monkeypatch.delenv("DASHBOARD_AUTH_PASS", raising=False)
    layout = Layout(tmp_path).ensure_dirs()

    line = "2026-12-23T06:30:00Z INF |  https://quiet-river-1234.trycloudflare.com  |"
    assert extract_quick_tunnel_url(line) == "https://quiet-river-1234.trycloudflare.com"
    assert extract_quick_tunnel_url("no url here") is None

    u1, p1 = ensure_dashboard_auth(layout)
    u2, p2 = ensure_dashboard_auth(layout)
    assert u1 == "jobtool"
    assert (u1, p1) == (u2, p2)
    assert len(p1) >= 12

    write_tunnel_state(
        layout,
        url="https://quiet-river-1234.trycloudflare.com",
        mode="quick",
        local_url="http://127.0.0.1:8765/",
        auth_enabled=True,
        auth_user=u1,
        cloudflared_pid=4242,
        status="ONLINE",
    )
    st = read_tunnel_state(layout)
    assert st["url"] == "https://quiet-river-1234.trycloudflare.com"
    assert st["status"] == "ONLINE"
    # Never leak password into logs/dashboard_tunnel.json.
    assert p1 not in layout.dashboard_tunnel_json.read_text(encoding="utf-8")
    assert layout.dashboard_url_txt.read_text(encoding="utf-8").strip() == st["url"]

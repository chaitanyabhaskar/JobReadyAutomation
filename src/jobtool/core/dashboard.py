"""Local HTML dashboard generator & optional localhost live server.

Aggregates read-only views from:
- ``tracker.csv`` (application status, timestamp, job id, resume path/fallback)
- ``logs/job_urls.json``, ``logs/rejections.csv``, ``logs/undelivered-notifications.log``
  (exact job URLs, plus canonical Naukri/Indeed URL fallback)
- ``logs/applied_mail_report.csv`` (confirmations, replies, rejections, hirer email)
- ``logs/ats_vetted_jobs.csv`` (direct Greenhouse/Lever/Ashby product matches)
- ``logs/linkedin_vetted_jobs.csv`` (vetted LinkedIn alert email matches)
- ``logs/follow_up_log.csv`` (drafted/sent follow-ups)
- ``logs/run-*.log`` (recent run summaries)

Zero external CDN dependencies, zero secrets embedded, and full HTML/JSON
escaping. Can either write a static ``logs/dashboard.html`` or run a
localhost-only HTTP server (``127.0.0.1``) with safe ``.docx`` downloads.
"""

from __future__ import annotations

import base64
import csv
import hmac
import json
import re
from collections import Counter
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from jobtool.core.company_guard import is_anonymous_company, normalize_company_name
from jobtool.io.layout import Layout, build_layout

_ACTIVE_STATUSES = {"APPLIED", "VIEWED", "SHORTLISTED", "INTERVIEW", "ASSESSMENT"}
_STATUS_ORDER = {
    "INTERVIEW": 1,
    "ASSESSMENT": 2,
    "SHORTLISTED": 3,
    "VIEWED": 4,
    "APPLIED": 5,
    "DIRECT_MATCH": 6,
    "LINKEDIN_ALERT": 7,
    "MANUAL_APPLY": 8,
    "NOT_COMPLETED": 9,
    "SKIPPED_NOT_FIT": 10,
    "FAILED_PARSING": 11,
    "SKIPPED_DUPLICATE": 12,
}


def _safe_http_url(url: str | None) -> str:
    u = (url or "").strip()
    if u.startswith(("http://", "https://")):
        return u
    return ""


def _fallback_url(platform: str, job_id: str) -> str:
    p = (platform or "").strip().lower()
    jid = (job_id or "").strip()
    if not jid:
        return ""
    if p == "naukri" and jid.isdigit():
        return f"https://www.naukri.com/job-listings-{jid}"
    if p == "indeed" and re.fullmatch(r"[0-9a-f]{10,16}", jid, re.IGNORECASE):
        return f"https://in.indeed.com/viewjob?jk={jid.lower()}"
    if p == "linkedin" and jid.isdigit():
        return f"https://www.linkedin.com/jobs/view/{jid}/"
    return ""


def _format_display_time(iso_ts: str) -> str:
    if not iso_ts:
        return ""
    try:
        dt = datetime.fromisoformat(iso_ts)
        return dt.astimezone().strftime("%Y-%m-%d %I:%M %p")
    except Exception:
        return iso_ts[:19].replace("T", " ")


def _load_url_map(layout: Layout) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Recover exact ``job_id -> url`` and rejection metadata from logs."""
    urls: dict[str, str] = {}
    rej_meta: dict[str, dict[str, str]] = {}

    rej = layout.rejections_log
    if rej.is_file():
        try:
            with rej.open("r", encoding="utf-8", newline="") as fh:
                for row in csv.DictReader(fh):
                    jid = (row.get("unique_job_id") or "").strip()
                    url = _safe_http_url(row.get("url"))
                    if jid and url:
                        urls[jid] = url
                    if jid:
                        rej_meta[jid] = {
                            "confidence": (row.get("llm_confidence") or "").strip(),
                            "reason": (row.get("reason") or "").strip(),
                        }
        except Exception:
            pass

    undel = layout.undelivered_notifications_log
    if undel.is_file():
        try:
            text = undel.read_text(encoding="utf-8", errors="ignore")
            for m in re.finditer(r"https://www\.naukri\.com/job-listings-[^\s]+-(\d{6,})", text):
                urls[m.group(1)] = _safe_http_url(m.group(0))
        except Exception:
            pass

    for path in (layout.logs_dir / "linkedin_vetted_jobs.csv", layout.logs_dir / "ats_vetted_jobs.csv"):
        if path.is_file():
            try:
                with path.open("r", encoding="utf-8", newline="") as fh:
                    for row in csv.DictReader(fh):
                        jid = (row.get("job_id") or "").strip()
                        url = _safe_http_url(row.get("url"))
                        if jid and url:
                            urls[jid] = url
            except Exception:
                pass

    cache = layout.job_urls_json
    if cache.is_file():
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for jid, url in data.items():
                    safe = _safe_http_url(str(url))
                    if jid and safe:
                        urls[str(jid)] = safe
        except Exception:
            pass

    return urls, rej_meta


def _load_mail_map(layout: Layout) -> dict[str, dict[str, str]]:
    path = layout.applied_mail_report_csv
    if not path.is_file():
        return {}
    out: dict[str, dict[str, str]] = {}
    try:
        with path.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                jid = (row.get("unique_job_id") or "").strip()
                if jid:
                    out[jid] = {
                        "confirmation_found": (row.get("confirmation_found") or "").lower(),
                        "replied": (row.get("replied") or "").lower(),
                        "rejected": (row.get("rejected") or "").lower(),
                        "last_email_type": (row.get("last_email_type") or "").strip(),
                        "last_email_date": _format_display_time(row.get("last_email_date") or ""),
                        "last_email_subject": (row.get("last_email_subject") or "").strip(),
                        "hirer_name": (row.get("hirer_name") or "").strip(),
                        "hirer_email": (row.get("hirer_email") or "").strip(),
                        "follow_up_status": (row.get("follow_up_status") or "").strip(),
                        "follow_up_eligible": (row.get("follow_up_eligible") or "").lower(),
                    }
    except Exception:
        pass
    return out


def _load_follow_ups(layout: Layout) -> list[dict[str, str]]:
    path = layout.follow_up_log_csv
    if not path.is_file():
        return []
    out: list[dict[str, str]] = []
    try:
        with path.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                out.append(
                    {
                        "timestamp": (row.get("timestamp") or "").strip(),
                        "time_display": _format_display_time(row.get("timestamp") or ""),
                        "status": (row.get("status") or "").strip(),
                        "company": (row.get("company") or "").strip(),
                        "title": (row.get("job_title") or "").strip(),
                        "job_id": (row.get("unique_job_id") or "").strip(),
                        "to_email": (row.get("to_email") or "").strip(),
                        "subject": (row.get("subject") or "").strip(),
                        "draft_path": (row.get("draft_path") or "").strip(),
                    }
                )
    except Exception:
        pass
    out.sort(key=lambda x: x["timestamp"], reverse=True)
    return out


def _load_recent_runs(layout: Layout, limit: int = 10) -> list[dict[str, str]]:
    runs: list[dict[str, str]] = []
    try:
        log_files = sorted(layout.logs_dir.glob("run-*.log"), reverse=True)[:10]
        pat = re.compile(
            r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4}).*Run complete:\s*"
            r"scanned=(\d+)\s+applied=(\d+)\s+skipped=(\d+)\s+degraded=(.*)$"
        )
        for lf in log_files:
            lines = lf.read_text(encoding="utf-8", errors="ignore").splitlines()
            for line in reversed(lines):
                m = pat.match(line.strip())
                if m:
                    runs.append(
                        {
                            "time": _format_display_time(m.group(1)),
                            "scanned": m.group(2),
                            "applied": m.group(3),
                            "skipped": m.group(4),
                            "degraded": m.group(5).strip(),
                        }
                    )
                    if len(runs) >= limit:
                        return runs
    except Exception:
        pass
    return runs


def _resume_payload(resume_ref: str, *, use_server_route: bool) -> tuple[str, str, bool]:
    """Return ``(filename, href, exists)`` for a resume path."""
    ref = (resume_ref or "").strip()
    if not ref:
        return "", "", False
    p = Path(ref)
    name = p.name
    exists = False
    try:
        exists = p.is_file()
    except OSError:
        exists = False
    if not exists:
        return name, "", False
    if use_server_route:
        from urllib.parse import quote
        return name, f"/resume?file={quote(name)}", True
    return name, p.resolve().as_uri(), True


def collect_dashboard_data(
    layout: Layout | None = None,
    *,
    use_server_route: bool = False,
    max_skipped_rows: int = 400,
) -> dict[str, Any]:
    """Aggregate all local tracking, email, ATS, and follow-up data."""
    layout = layout if layout is not None else build_layout()
    url_map, rej_meta = _load_url_map(layout)
    mail_map = _load_mail_map(layout)
    follow_ups = _load_follow_ups(layout)
    recent_runs = _load_recent_runs(layout)
    manual_state: dict[str, dict[str, Any]] = {}
    if layout.manual_apply_state_json.is_file():
        try:
            raw_ms = json.loads(layout.manual_apply_state_json.read_text(encoding="utf-8"))
            if isinstance(raw_ms, dict) and isinstance(raw_ms.get("items"), dict):
                manual_state = raw_ms["items"]
        except Exception:
            manual_state = {}

    # Deduplicate tracker.csv by unique_job_id, keeping the highest/most-recent row.
    by_id: dict[str, dict[str, str]] = {}
    if layout.tracker_csv.is_file():
        with layout.tracker_csv.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                jid = (row.get("unique_job_id") or "").strip()
                if not jid:
                    continue
                prev = by_id.get(jid)
                if prev is None:
                    by_id[jid] = row
                    continue
                cur_st = (row.get("status") or "").strip()
                prev_st = (prev.get("status") or "").strip()
                cur_active = cur_st in _ACTIVE_STATUSES
                prev_active = prev_st in _ACTIVE_STATUSES
                if cur_active and not prev_active:
                    by_id[jid] = row
                elif cur_active == prev_active and (row.get("timestamp") or "") >= (prev.get("timestamp") or ""):
                    by_id[jid] = row

    rows: list[dict[str, Any]] = []
    skipped_rows: list[dict[str, Any]] = []
    status_counts: Counter[str] = Counter()
    active_company_counts: Counter[str] = Counter()

    for jid, raw in by_id.items():
        status = (raw.get("status") or "").strip()
        company = (raw.get("company") or "").strip()
        title = (raw.get("job_title") or "").strip()
        platform = (raw.get("platform") or "").strip()
        ts = (raw.get("timestamp") or "").strip()
        resume_ref = (raw.get("resume_reference") or "").strip()
        fallback = (raw.get("resume_fallback") or "").strip().lower() == "true"

        exact_url = url_map.get(jid, "")
        link_url = exact_url or _fallback_url(platform, jid)
        is_exact_url = bool(exact_url)
        r_name, r_href, r_exists = _resume_payload(resume_ref, use_server_route=use_server_route)
        mail = mail_map.get(jid, {})
        meta = rej_meta.get(jid, {})
        ms = manual_state.get(jid, {})
        ms_note = ""
        if ms and ms.get("status") not in (None, "", "QUEUED"):
            ms_note = f"Agent: {ms.get('status')} — {ms.get('note') or ''}".strip()

        entry: dict[str, Any] = {
            "job_id": jid,
            "status": status,
            "company": company or "(Unknown)",
            "title": title or "(Untitled)",
            "platform": platform or "unknown",
            "timestamp": ts,
            "time_display": _format_display_time(ts),
            "resume_name": r_name,
            "resume_href": r_href,
            "resume_exists": r_exists,
            "resume_fallback": fallback,
            "url": link_url,
            "url_exact": is_exact_url,
            "category": "",
            "location": "",
            "confidence": meta.get("confidence", ""),
            "reason": " | ".join(p for p in (meta.get("reason", ""), ms_note) if p),
            "mail_type": mail.get("last_email_type", ""),
            "mail_date": mail.get("last_email_date", ""),
            "mail_subject": mail.get("last_email_subject", ""),
            "confirmed": mail.get("confirmation_found") == "true",
            "replied": mail.get("replied") == "true",
            "rejected": mail.get("rejected") == "true",
            "hirer_name": mail.get("hirer_name", ""),
            "hirer_email": mail.get("hirer_email", ""),
            "follow_up_status": mail.get("follow_up_status", ""),
            "group": "active" if status in _ACTIVE_STATUSES else ("manual" if status in ("MANUAL_APPLY", "NOT_COMPLETED") else "skipped"),
        }
        status_counts[status] += 1
        if status in _ACTIVE_STATUSES:
            rows.append(entry)
            if company and not is_anonymous_company(company):
                active_company_counts[normalize_company_name(company)] += 1
        elif status in ("MANUAL_APPLY", "NOT_COMPLETED"):
            rows.append(entry)
        else:
            skipped_rows.append(entry)

    # Append vetted direct ATS & LinkedIn email-alert matches.
    direct_count = 0
    for path, status_label, platform_label, group_label in (
        (layout.logs_dir / "ats_vetted_jobs.csv", "DIRECT_MATCH", "ats", "manual"),
        (layout.logs_dir / "linkedin_vetted_jobs.csv", "LINKEDIN_ALERT", "linkedin", "manual"),
    ):
        if not path.is_file():
            continue
        try:
            with path.open("r", encoding="utf-8", newline="") as fh:
                for raw in csv.DictReader(fh):
                    jid = (raw.get("job_id") or "").strip()
                    if not jid:
                        continue
                    r_name, r_href, r_exists = _resume_payload(
                        raw.get("resume_path") or "", use_server_route=use_server_route
                    )
                    direct_count += 1
                    status_counts[status_label] += 1
                    ms = manual_state.get(jid, {})
                    ms_note = (
                        f"Agent: {ms.get('status')} — {ms.get('note') or ''}".strip()
                        if ms and ms.get("status") not in (None, "", "QUEUED")
                        else ""
                    )
                    rows.append(
                        {
                            "job_id": jid,
                            "status": status_label,
                            "company": (raw.get("company") or "").strip() or "(Unknown)",
                            "title": (raw.get("title") or "").strip() or "(Untitled)",
                            "platform": f"{raw.get('provider') or platform_label}",
                            "timestamp": (raw.get("found_at") or "").strip(),
                            "time_display": _format_display_time(raw.get("found_at") or ""),
                            "resume_name": r_name,
                            "resume_href": r_href,
                            "resume_exists": r_exists,
                            "resume_fallback": False,
                            "url": _safe_http_url(raw.get("url")),
                            "url_exact": True,
                            "category": (raw.get("category") or "").strip(),
                            "location": (raw.get("location") or "").strip(),
                            "confidence": (raw.get("confidence") or "").strip(),
                            "reason": " | ".join(p for p in ((raw.get("reason") or "").strip(), ms_note) if p),
                            "mail_type": "",
                            "mail_date": "",
                            "mail_subject": "",
                            "confirmed": False,
                            "replied": False,
                            "rejected": False,
                            "hirer_name": "",
                            "hirer_email": "",
                            "follow_up_status": "",
                            "group": group_label,
                        }
                    )
        except Exception:
            pass

    rows.sort(key=lambda r: r["timestamp"], reverse=True)
    skipped_rows.sort(key=lambda r: r["timestamp"], reverse=True)
    skipped_capped = skipped_rows[:max_skipped_rows]

    active_rows = [r for r in rows if r["group"] == "active"]
    replied_count = sum(1 for r in active_rows if r["replied"])
    rejected_count = sum(1 for r in active_rows if r["rejected"])
    assess_interview = sum(
        1 for r in active_rows if r["status"] in ("ASSESSMENT", "INTERVIEW") or r["mail_type"] in ("ASSESSMENT", "INTERVIEW")
    )
    confirmed_count = sum(1 for r in active_rows if r["confirmed"])

    return {
        "generated_at": datetime.now().astimezone().strftime("%Y-%m-%d %I:%M:%S %p %Z"),
        "kpis": {
            "active_applied": len(active_rows),
            "unique_companies": len(active_company_counts),
            "manual_apply": status_counts["MANUAL_APPLY"],
            "direct_matches": direct_count,
            "confirmed": confirmed_count,
            "replied": replied_count,
            "assessment_interview": assess_interview,
            "rejected": rejected_count,
            "follow_ups": len(follow_ups),
            "skipped_total": len(skipped_rows),
        },
        "status_counts": [
            {"status": k, "count": v}
            for k, v in sorted(status_counts.items(), key=lambda kv: (_STATUS_ORDER.get(kv[0], 99), -kv[1]))
        ],
        "top_companies": [
            {"company": c.title(), "count": n}
            for c, n in active_company_counts.most_common(12)
        ],
        "rows": rows,
        "skipped_rows": skipped_capped,
        "follow_ups": follow_ups,
        "recent_runs": recent_runs,
    }


def _safe_json_for_script(data: Any) -> str:
    """Serialize JSON safely for embedding inside a ``<script>`` tag."""
    return (
        json.dumps(data, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_dashboard_html(data: dict[str, Any], *, live_mode: bool = False) -> str:
    embedded = _safe_json_for_script(data)
    live_flag = "true" if live_mode else "false"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>JobTool Application Dashboard</title>
<style>
  :root {{
    --bg: #0f172a;
    --panel: #1e293b;
    --panel-2: #162033;
    --border: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --green: #22c55e;
    --amber: #f59e0b;
    --red: #ef4444;
    --violet: #a78bfa;
    --cyan: #06b6d4;
  }}
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }}
  header {{
    padding: 20px 28px;
    border-bottom: 1px solid var(--border);
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 12px;
    background: var(--panel-2);
  }}
  h1 {{ margin: 0; font-size: 20px; font-weight: 700; letter-spacing: -0.01em; }}
  .subtitle {{ color: var(--muted); font-size: 13px; margin-top: 2px; }}
  main {{ padding: 20px 28px 40px; max-width: 1560px; margin: 0 auto; }}
  .kpis {{
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
    gap: 12px;
    margin-bottom: 20px;
  }}
  .kpi {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px 16px;
    cursor: pointer;
    transition: border-color .15s, transform .1s;
  }}
  .kpi:hover {{ border-color: var(--accent); transform: translateY(-1px); }}
  .kpi .label {{ font-size: 12px; color: var(--muted); }}
  .kpi .value {{ font-size: 26px; font-weight: 700; margin-top: 4px; }}
  .kpi.green .value {{ color: var(--green); }}
  .kpi.amber .value {{ color: var(--amber); }}
  .kpi.red .value {{ color: var(--red); }}
  .kpi.violet .value {{ color: var(--violet); }}
  .kpi.cyan .value {{ color: var(--cyan); }}
  .grid-2 {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 16px;
    margin-bottom: 20px;
  }}
  @media (max-width: 900px) {{ .grid-2 {{ grid-template-columns: 1fr; }} main {{ padding: 14px; }} }}
  .card {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 16px;
  }}
  .card h2 {{ margin: 0 0 12px; font-size: 14px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }}
  .bar-row {{ display: grid; grid-template-columns: 155px 1fr 48px; align-items: center; gap: 10px; margin-bottom: 7px; font-size: 13px; }}
  .bar-track {{ background: #0f172a; border-radius: 6px; height: 10px; overflow: hidden; }}
  .bar-fill {{ height: 100%; background: var(--accent); border-radius: 6px; }}
  .bar-count {{ text-align: right; color: var(--muted); font-variant-numeric: tabular-nums; }}
  .tabs {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 14px; }}
  .tab {{
    background: var(--panel);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 8px 14px;
    border-radius: 8px;
    font-size: 13px;
    cursor: pointer;
  }}
  .tab.active {{ background: var(--accent); border-color: var(--accent); color: #0b1120; font-weight: 600; }}
  .controls {{
    display: flex;
    flex-wrap: wrap;
    gap: 10px;
    margin-bottom: 12px;
    align-items: center;
  }}
  input, select, button.btn {{
    background: var(--panel-2);
    border: 1px solid var(--border);
    color: var(--text);
    border-radius: 8px;
    padding: 8px 12px;
    font-size: 13px;
  }}
  input[type="search"] {{ min-width: 260px; flex: 1; }}
  button.btn {{ cursor: pointer; }}
  button.btn:hover {{ border-color: var(--accent); }}
  .table-wrap {{
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 10px;
    overflow: auto;
    max-height: 70vh;
  }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; min-width: 980px; }}
  th, td {{ padding: 10px 12px; border-bottom: 1px solid var(--border); text-align: left; vertical-align: top; }}
  th {{
    position: sticky;
    top: 0;
    background: var(--panel-2);
    color: var(--muted);
    font-weight: 600;
    cursor: pointer;
    user-select: none;
    white-space: nowrap;
    z-index: 2;
  }}
  th:hover {{ color: var(--text); }}
  tr:hover td {{ background: rgba(56, 189, 248, 0.05); }}
  .badge {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 600;
    white-space: nowrap;
  }}
  .b-APPLIED {{ background: rgba(56,189,248,.16); color: #7dd3fc; }}
  .b-VIEWED {{ background: rgba(6,182,212,.18); color: #67e8f9; }}
  .b-SHORTLISTED {{ background: rgba(167,139,250,.2); color: #c4b5fd; }}
  .b-ASSESSMENT, .b-INTERVIEW {{ background: rgba(34,197,94,.2); color: #86efac; }}
  .b-DIRECT_MATCH, .b-LINKEDIN_ALERT {{ background: rgba(245,158,11,.2); color: #fcd34d; }}
  .b-MANUAL_APPLY, .b-NOT_COMPLETED {{ background: rgba(245,158,11,.14); color: #fbbf24; }}
  .b-REJECTION {{ background: rgba(239,68,68,.2); color: #fca5a5; }}
  .b-REPLY {{ background: rgba(34,197,94,.16); color: #86efac; }}
  .b-CONFIRMATION {{ background: rgba(148,163,184,.2); color: #cbd5e1; }}
  .b-SKIPPED_NOT_FIT, .b-FAILED_PARSING, .b-SKIPPED_DUPLICATE {{ background: rgba(148,163,184,.16); color: #94a3b8; }}
  .sub {{ font-size: 11.5px; color: var(--muted); margin-top: 3px; }}
  a {{ color: var(--accent); text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  .mono {{ font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; font-size: 12px; }}
  .empty {{ padding: 28px; text-align: center; color: var(--muted); }}
  .runs {{ margin-top: 20px; }}
  .pill-btn {{ font-size: 11px; padding: 2px 7px; border-radius: 6px; background: rgba(245,158,11,.15); color: #fcd34d; display: inline-block; margin-left: 4px; }}
</style>
</head>
<body>
<header>
  <div>
    <h1>JobTool Application Dashboard</h1>
    <div class="subtitle" id="generatedAt">Generated:</div>
  </div>
  <div style="display:flex;gap:8px;align-items:center;">
    <button class="btn" id="refreshBtn" style="display:none;">Refresh</button>
    <button class="btn" id="exportBtn">Export CSV</button>
  </div>
</header>
<main>
  <section class="kpis" id="kpiGrid"></section>

  <section class="grid-2">
    <div class="card">
      <h2>Status Breakdown</h2>
      <div id="statusBars"></div>
    </div>
    <div class="card">
      <h2>Top Companies Applied</h2>
      <div id="companyBars"></div>
    </div>
  </section>

  <div class="tabs" id="tabs"></div>

  <div class="controls">
    <input type="search" id="searchInput" placeholder="Search company, role, job ID, resume, email...">
    <select id="statusFilter"><option value="">All Statuses</option></select>
    <select id="platformFilter"><option value="">All Platforms</option></select>
    <span class="subtitle" id="rowCount"></span>
  </div>

  <div class="table-wrap">
    <table id="mainTable">
      <thead id="tableHead"></thead>
      <tbody id="tableBody"></tbody>
    </table>
  </div>

  <section class="card runs">
    <h2>Recent Scheduled Runs</h2>
    <div id="recentRuns"></div>
  </section>
</main>

<script>
const LIVE_MODE = {live_flag};
let DATA = {embedded};
let activeTab = "active";
let sortKey = "timestamp";
let sortDir = "desc";

function esc(v) {{
  return String(v == null ? "" : v)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}}
function safeHref(url) {{
  const s = String(url || "").trim();
  if (s.startsWith("https://") || s.startsWith("http://") || s.startsWith("file:///") || s.startsWith("/resume?")) return s;
  return "";
}}

function renderHeader() {{
  document.getElementById("generatedAt").textContent =
    "Updated: " + (DATA.generated_at || "") + (LIVE_MODE ? " (live server)" : " (static snapshot)");
  if (LIVE_MODE) document.getElementById("refreshBtn").style.display = "inline-block";
}}

function renderKpis() {{
  const k = DATA.kpis || {{}};
  const items = [
    ["Applied / Active", k.active_applied, "cyan", "active"],
    ["Unique Companies", k.unique_companies, "", "active"],
    ["Direct ATS + LinkedIn", k.direct_matches, "amber", "manual"],
    ["Manual Apply", k.manual_apply, "amber", "manual"],
    ["Confirmed", k.confirmed, "", "mail"],
    ["Replied", k.replied, "green", "mail"],
    ["Assessment / Interview", k.assessment_interview, "green", "mail"],
    ["Rejected", k.rejected, "red", "mail"],
    ["Follow-Ups", k.follow_ups, "violet", "followups"],
    ["Skipped / Not Fit", k.skipped_total, "", "skipped"],
  ];
  document.getElementById("kpiGrid").innerHTML = items.map(([lbl, val, cls, tab]) =>
    `<div class="kpi ${{cls}}" data-tab="${{tab}}"><div class="label">${{esc(lbl)}}</div><div class="value">${{esc(val ?? 0)}}</div></div>`
  ).join("");
  document.querySelectorAll(".kpi").forEach(el => {{
    el.onclick = () => {{ activeTab = el.dataset.tab; renderTabs(); renderFilters(); renderTable(); }};
  }});
}}

function renderBars(elId, items, labelKey) {{
  const max = Math.max(1, ...items.map(x => x.count || 0));
  document.getElementById(elId).innerHTML = items.length ? items.map(x =>
    `<div class="bar-row"><div>${{esc(x[labelKey])}}</div><div class="bar-track"><div class="bar-fill" style="width:${{Math.round(100 * (x.count || 0) / max)}}%"></div></div><div class="bar-count">${{esc(x.count)}}</div></div>`
  ).join("") : `<div class="subtitle">No data yet</div>`;
}}

function renderTabs() {{
  const tabs = [
    ["active", "Applied & Active"],
    ["manual", "Needs Action (Manual + ATS + LinkedIn)"],
    ["mail", "Mail Updates"],
    ["followups", "Follow-Ups"],
    ["skipped", "Skipped / Not Fit"],
    ["all", "All"],
  ];
  document.getElementById("tabs").innerHTML = tabs.map(([id, label]) =>
    `<button class="tab ${{activeTab === id ? "active" : ""}}" data-tab="${{id}}">${{esc(label)}}</button>`
  ).join("");
  document.querySelectorAll(".tab").forEach(btn => {{
    btn.onclick = () => {{ activeTab = btn.dataset.tab; renderTabs(); renderFilters(); renderTable(); }};
  }});
}}

function currentDataset() {{
  if (activeTab === "followups") return DATA.follow_ups || [];
  if (activeTab === "active") return (DATA.rows || []).filter(r => r.group === "active");
  if (activeTab === "manual") return (DATA.rows || []).filter(r => r.group === "manual");
  if (activeTab === "mail") return (DATA.rows || []).filter(r => r.group === "active" && (r.confirmed || r.replied || r.rejected || r.mail_type));
  if (activeTab === "skipped") return DATA.skipped_rows || [];
  return [...(DATA.rows || []), ...(DATA.skipped_rows || [])];
}}

function renderFilters() {{
  const ds = currentDataset();
  const statuses = [...new Set(ds.map(r => r.status).filter(Boolean))].sort();
  const platforms = [...new Set(ds.map(r => r.platform).filter(Boolean))].sort();
  const sf = document.getElementById("statusFilter");
  const pf = document.getElementById("platformFilter");
  const prevS = sf.value, prevP = pf.value;
  sf.innerHTML = `<option value="">All Statuses</option>` + statuses.map(s => `<option value="${{esc(s)}}">${{esc(s)}}</option>`).join("");
  pf.innerHTML = `<option value="">All Platforms</option>` + platforms.map(p => `<option value="${{esc(p)}}">${{esc(p)}}</option>`).join("");
  sf.value = statuses.includes(prevS) ? prevS : "";
  pf.value = platforms.includes(prevP) ? prevP : "";
  pf.style.display = activeTab === "followups" ? "none" : "inline-block";
}}

function filteredRows() {{
  const q = document.getElementById("searchInput").value.trim().toLowerCase();
  const st = document.getElementById("statusFilter").value;
  const pl = document.getElementById("platformFilter").value;
  const list = currentDataset().filter(r => {{
    if (st && r.status !== st) return false;
    if (pl && activeTab !== "followups" && r.platform !== pl) return false;
    if (q) {{
      const hay = Object.values(r).join(" ").toLowerCase();
      if (!hay.includes(q)) return false;
    }}
    return true;
  }});
  list.sort((a, b) => {{
    const av = String(a[sortKey] || "").toLowerCase();
    const bv = String(b[sortKey] || "").toLowerCase();
    if (av < bv) return sortDir === "asc" ? -1 : 1;
    if (av > bv) return sortDir === "asc" ? 1 : -1;
    return 0;
  }});
  return list;
}}

function renderTable() {{
  const head = document.getElementById("tableHead");
  const body = document.getElementById("tableBody");
  const rows = filteredRows();
  document.getElementById("rowCount").textContent = `${{rows.length}} row(s)`;

  if (activeTab === "followups") {{
    const cols = [["status","Status"],["company","Company"],["title","Role"],["to_email","To Email"],["time_display","Date & Time"],["job_id","Job ID"],["subject","Subject"]];
    head.innerHTML = `<tr>` + cols.map(([k, lbl]) => `<th data-sort="${{k}}">${{esc(lbl)}}</th>`).join("") + `</tr>`;
    body.innerHTML = rows.length ? rows.map(r => `<tr>
      <td><span class="badge b-${{esc(r.status)}}">${{esc(r.status)}}</span></td>
      <td>${{esc(r.company)}}</td>
      <td>${{esc(r.title)}}</td>
      <td class="mono">${{esc(r.to_email)}}</td>
      <td class="mono">${{esc(r.time_display)}}</td>
      <td class="mono">${{esc(r.job_id)}}</td>
      <td>${{esc(r.subject)}}</td>
    </tr>`).join("") : `<tr><td colspan="7" class="empty">No follow-ups drafted or sent yet.</td></tr>`;
  }} else {{
    const cols = [["status","Status"],["company","Company"],["title","Role"],["platform","Source"],["timestamp","Date & Time"],["job_id","Job ID"],["resume_name","Applied Resume"],["url","Link"]];
    head.innerHTML = `<tr>` + cols.map(([k, lbl]) => `<th data-sort="${{k}}">${{esc(lbl)}}${{sortKey === k ? (sortDir === "asc" ? " ▲" : " ▼") : ""}}</th>`).join("") + `</tr>`;
    body.innerHTML = rows.length ? rows.map(r => {{
      const mailBadge = r.rejected
        ? `<div class="sub"><span class="badge b-REJECTION">REJECTED</span> ${{esc(r.mail_subject)}}</div>`
        : r.mail_type
          ? `<div class="sub"><span class="badge b-${{esc(r.mail_type)}}">${{esc(r.mail_type)}}</span> ${{esc(r.mail_subject)}}</div>`
          : "";
      const hirer = r.hirer_email ? `<div class="sub">Hirer: <span class="mono">${{esc(r.hirer_email)}}</span></div>` : "";
      const meta = r.reason ? `<div class="sub">${{r.confidence ? `[${{esc(r.confidence)}}] ` : ""}}${{esc(r.reason)}}</div>` : "";
      const loc = r.location ? `<div class="sub">${{esc(r.location)}}</div>` : "";
      const rHref = safeHref(r.resume_href);
      const resumeCell = r.resume_name
        ? (rHref ? `<a href="${{esc(rHref)}}" target="_blank" rel="noopener noreferrer" class="mono">${{esc(r.resume_name)}}</a>` : `<span class="mono">${{esc(r.resume_name)}}</span>`)
          + (r.resume_fallback ? `<span class="pill-btn">BASE</span>` : "")
        : `<span class="sub">—</span>`;
      const jHref = safeHref(r.url);
      const linkCell = jHref
        ? `<a href="${{esc(jHref)}}" target="_blank" rel="noopener noreferrer">${{r.url_exact ? "Open Job ↗" : "Lookup ↗"}}</a>`
        : `<span class="sub">—</span>`;
      return `<tr>
        <td><span class="badge b-${{esc(r.status)}}">${{esc(r.status)}}</span>${{mailBadge}}</td>
        <td><strong>${{esc(r.company)}}</strong>${{hirer}}</td>
        <td>${{esc(r.title)}}${{loc}}${{meta}}</td>
        <td>${{esc(r.platform)}}${{r.category ? `<div class="sub">${{esc(r.category)}}</div>` : ""}}</td>
        <td class="mono">${{esc(r.time_display)}}</td>
        <td class="mono">${{esc(r.job_id)}}</td>
        <td>${{resumeCell}}</td>
        <td>${{linkCell}}</td>
      </tr>`;
    }}).join("") : `<tr><td colspan="8" class="empty">No matching records.</td></tr>`;
  }}

  head.querySelectorAll("th[data-sort]").forEach(th => {{
    th.onclick = () => {{
      const k = th.dataset.sort;
      if (sortKey === k) sortDir = sortDir === "asc" ? "desc" : "asc";
      else {{ sortKey = k; sortDir = k === "timestamp" ? "desc" : "asc"; }}
      renderTable();
    }};
  }});
}}

function renderRuns() {{
  const runs = DATA.recent_runs || [];
  document.getElementById("recentRuns").innerHTML = runs.length
    ? runs.map(r => `<div class="bar-row" style="grid-template-columns:180px 1fr 120px;">
        <span class="mono">${{esc(r.time)}}</span>
        <span>Scanned: <b>${{esc(r.scanned)}}</b> &nbsp;|&nbsp; Applied: <b>${{esc(r.applied)}}</b> &nbsp;|&nbsp; Skipped: <b>${{esc(r.skipped)}}</b></span>
        <span class="sub">degraded=${{esc(r.degraded)}}</span>
      </div>`).join("")
    : `<div class="subtitle">No runs logged yet.</div>`;
}}

function exportCsv() {{
  const rows = filteredRows();
  if (!rows.length) return;
  const cols = activeTab === "followups"
    ? ["status","company","title","to_email","time_display","job_id","subject"]
    : ["status","company","title","platform","time_display","job_id","resume_name","url","mail_type","hirer_email","reason"];
  const escCsv = v => `"${{String(v == null ? "" : v).replace(/"/g, '""')}}"`;
  const csv = [cols.join(",")].concat(rows.map(r => cols.map(c => escCsv(r[c])).join(","))).join("\\n");
  const blob = new Blob([csv], {{type: "text/csv;charset=utf-8;"}});
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `jobtool_${{activeTab}}.csv`;
  a.click();
}}

function renderAll() {{
  renderHeader();
  renderKpis();
  renderBars("statusBars", DATA.status_counts || [], "status");
  renderBars("companyBars", DATA.top_companies || [], "company");
  renderTabs();
  renderFilters();
  renderTable();
  renderRuns();
}}

document.getElementById("searchInput").oninput = renderTable;
document.getElementById("statusFilter").onchange = renderTable;
document.getElementById("platformFilter").onchange = renderTable;
document.getElementById("exportBtn").onclick = exportCsv;
document.getElementById("refreshBtn").onclick = async () => {{
  const r = await fetch("/api/data");
  if (r.ok) {{ DATA = await r.json(); renderAll(); }}
}};

renderAll();
</script>
</body>
</html>
"""


def build_dashboard(layout: Layout | None = None) -> Path:
    """Build and atomically write ``logs/dashboard.html``."""
    layout = layout if layout is not None else build_layout(create=True)
    data = collect_dashboard_data(layout, use_server_route=False)
    html_text = render_dashboard_html(data, live_mode=False)
    path = layout.dashboard_html
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".html.tmp")
    tmp.write_text(html_text, encoding="utf-8")
    tmp.replace(path)
    return path


def _allowed_resume_dirs(layout: Layout, resume_output_folder: str = "") -> list[Path]:
    dirs = [layout.resume_dir.resolve(), layout.resume_tailored_dir.resolve()]
    if resume_output_folder:
        try:
            dirs.append(Path(resume_output_folder).expanduser().resolve())
        except Exception:
            pass
    return dirs


def resolve_safe_resume_file(filename: str, allowed_dirs: list[Path]) -> Path | None:
    """Resolve ``filename`` strictly inside ``allowed_dirs`` (blocks traversal)."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return None
    if not filename.lower().endswith(".docx"):
        return None
    for d in allowed_dirs:
        candidate = (d / filename).resolve()
        if candidate.parent == d and candidate.is_file():
            return candidate
    return None


def create_dashboard_server(
    layout: Layout | None = None,
    *,
    resume_output_folder: str = "",
    host: str = "127.0.0.1",
    port: int = 8765,
    auth_user: str = "",
    auth_password: str = "",
) -> ThreadingHTTPServer:
    """Create the localhost HTTP server (with optional HTTP Basic Auth)."""
    layout = layout if layout is not None else build_layout(create=True)
    allowed_dirs = _allowed_resume_dirs(layout, resume_output_folder)
    auth_enabled = bool(auth_user and auth_password)
    expected_token = (
        base64.b64encode(f"{auth_user}:{auth_password}".encode("utf-8")).decode("ascii")
        if auth_enabled
        else ""
    )

    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:  # quiet
            return

        def _send_security_headers(self) -> None:
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")

        def _check_auth(self) -> bool:
            if not auth_enabled:
                return True
            header = self.headers.get("Authorization") or ""
            if header.startswith("Basic "):
                provided = header[6:].strip()
                if hmac.compare_digest(provided, expected_token):
                    return True
            body = b"Authentication required."
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="JobTool Dashboard", charset="UTF-8"')
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)
            return False

        def do_GET(self) -> None:  # noqa: N802
            if not self._check_auth():
                return
            parsed = urlsplit(self.path)
            if parsed.path in ("/", "/index.html"):
                data = collect_dashboard_data(layout, use_server_route=True)
                body = render_dashboard_html(data, live_mode=True).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/api/data":
                data = collect_dashboard_data(layout, use_server_route=True)
                body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/healthz":
                body = b"ok"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(body)
                return
            if parsed.path == "/resume":
                qs = parse_qs(parsed.query)
                fname = (qs.get("file") or [""])[0]
                target = resolve_safe_resume_file(fname, allowed_dirs)
                if target is None:
                    self.send_error(404, "Resume not found")
                    return
                raw = target.read_bytes()
                self.send_response(200)
                self.send_header(
                    "Content-Type",
                    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                )
                self.send_header("Content-Disposition", f'attachment; filename="{target.name}"')
                self.send_header("Content-Length", str(len(raw)))
                self._send_security_headers()
                self.end_headers()
                self.wfile.write(raw)
                return
            self.send_error(404, "Not found")

    return ThreadingHTTPServer((host, port), _Handler)


def serve_dashboard(
    layout: Layout | None = None,
    *,
    resume_output_folder: str = "",
    host: str = "127.0.0.1",
    port: int = 8765,
    auth_user: str = "",
    auth_password: str = "",
) -> None:
    """Serve live dashboard on localhost with safe ``.docx`` resume downloads."""
    server = create_dashboard_server(
        layout,
        resume_output_folder=resume_output_folder,
        host=host,
        port=port,
        auth_user=auth_user,
        auth_password=auth_password,
    )
    print(f"Dashboard running at http://{host}:{port}/  (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


__all__ = [
    "collect_dashboard_data",
    "render_dashboard_html",
    "build_dashboard",
    "resolve_safe_resume_file",
    "create_dashboard_server",
    "serve_dashboard",
]

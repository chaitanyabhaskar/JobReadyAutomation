"""Data access layer for the FastAPI dashboard backend.

Supports two seamless modes:
1. **Local / Live mode**: imports ``jobtool.core.dashboard.collect_dashboard_data``
   and reads directly from ``tracker.csv``, ``logs/``, and ``resume/`` in real time.
2. **Render / Snapshot mode**: reads ``webapp/snapshot/dashboard_data.json`` (populated
   by ``scripts/sync_render_dashboard.py`` or pushed via ``POST /api/sync``) and
   serves safe ``.docx`` files from ``webapp/snapshot/resumes/`` when present.

Also persists lightweight UI edits (personal notes / status overrides) without
mutating the core 8-column ``tracker.csv`` schema.
"""

from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

from webapp.backend import db as pg_db

APP_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = APP_ROOT / "src"
SNAPSHOT_DIR = APP_ROOT / "webapp" / "snapshot"
SNAPSHOT_FILE = SNAPSHOT_DIR / "dashboard_data.json"
SNAPSHOT_RESUMES_DIR = SNAPSHOT_DIR / "resumes"
OVERRIDES_FILE = APP_ROOT / "state" / "dashboard_overrides.json"
SNAPSHOT_OVERRIDES_FILE = SNAPSHOT_DIR / "overrides.json"

if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _save_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _overrides_path() -> Path:
    if (APP_ROOT / "tracker.csv").is_file():
        return OVERRIDES_FILE
    return SNAPSHOT_OVERRIDES_FILE


def load_overrides() -> dict[str, dict[str, str]]:
    if pg_db.is_db_configured():
        try:
            return pg_db.load_overrides_db()
        except Exception:
            pass
    data = _load_json(_overrides_path())
    return data if isinstance(data, dict) else {}


def save_override(job_id: str, *, status: str | None = None, note: str | None = None) -> dict[str, str]:
    if pg_db.is_db_configured():
        return pg_db.save_override_db(job_id, status=status, note=note)
    overrides = load_overrides()
    entry = dict(overrides.get(job_id) or {})
    if status is not None and status.strip():
        entry["status"] = status.strip().upper()[:40]
    if note is not None:
        entry["note"] = note.strip()[:500]
    entry["updated_at"] = datetime.now().astimezone().isoformat()
    overrides[job_id] = entry
    _save_json_atomic(_overrides_path(), overrides)
    return entry


def _rewrite_resume_hrefs(rows: list[dict[str, Any]]) -> None:
    from urllib.parse import quote

    for row in rows:
        name = (row.get("resume_name") or "").strip()
        if name and row.get("resume_exists"):
            row["resume_href"] = f"/api/resume/{quote(name)}"


def _build_chart_series(data: dict[str, Any]) -> dict[str, Any]:
    rows = data.get("rows") or []
    status_counter: Counter[str] = Counter()
    platform_counter: Counter[str] = Counter()
    company_counter: Counter[str] = Counter()
    day_applied: Counter[str] = Counter()
    day_other: Counter[str] = Counter()

    active_set = {"APPLIED", "VIEWED", "SHORTLISTED", "INTERVIEW", "ASSESSMENT"}

    for r in rows:
        st = str(r.get("status") or "UNKNOWN")
        plat = str(r.get("platform") or "other").lower()
        co = str(r.get("company") or "").strip()
        ts = str(r.get("timestamp") or "")[:10]
        status_counter[st] += 1
        platform_counter[plat] += 1
        if co and st in active_set:
            company_counter[co] += 1
        if len(ts) == 10 and ts[4] == "-":
            if st in active_set:
                day_applied[ts] += 1
            else:
                day_other[ts] += 1

    all_days = sorted(set(day_applied.keys()) | set(day_other.keys()))[-14:]
    timeline = [
        {
            "date": d[5:],
            "full_date": d,
            "applied": day_applied.get(d, 0),
            "queued_or_matched": day_other.get(d, 0),
        }
        for d in all_days
    ]

    kpis = data.get("kpis") or {}
    funnel = [
        {"stage": "Applied", "count": int(kpis.get("active_applied", 0))},
        {"stage": "Confirmed", "count": int(kpis.get("confirmed", 0))},
        {"stage": "Replied", "count": int(kpis.get("replied", 0))},
        {"stage": "Assessment / Int.", "count": int(kpis.get("assessment_interview", 0))},
    ]

    return {
        "timeline": timeline,
        "by_status": [{"name": k, "value": v} for k, v in status_counter.most_common()],
        "by_platform": [{"name": k.title(), "value": v} for k, v in platform_counter.most_common()],
        "top_companies": [{"name": k, "count": v} for k, v in company_counter.most_common(10)],
        "funnel": funnel,
    }


def _enrich_data(raw: dict[str, Any], *, data_source: str) -> dict[str, Any]:
    data = json.loads(json.dumps(raw))  # safe deep copy
    rows = data.get("rows") or []
    _rewrite_resume_hrefs(rows)

    overrides = load_overrides()
    for r in rows:
        jid = str(r.get("job_id") or "")
        ov = overrides.get(jid)
        if ov:
            if ov.get("note"):
                r["user_note"] = ov["note"]
            if ov.get("status"):
                r["user_status"] = ov["status"]

    # Attach manual-apply agent queue items for the dedicated Queue view.
    queue_items: list[dict[str, Any]] = []
    if data_source == "local":
        ms_path = APP_ROOT / "logs" / "manual_apply_state.json"
        raw_ms = _load_json(ms_path)
        items = raw_ms.get("items") if isinstance(raw_ms.get("items"), dict) else {}
        for it in items.values():
            if isinstance(it, dict):
                queue_items.append(it)
        queue_items.sort(key=lambda x: (int(x.get("priority", 9)), x.get("updated_at", "")), reverse=False)
        data["manual_queue"] = queue_items
    elif "manual_queue" not in data:
        data["manual_queue"] = []

    data["charts"] = _build_chart_series(data)
    data["data_source"] = data_source
    return data


def get_dashboard_payload() -> dict[str, Any]:
    """Load live local data when available, else Neon Postgres, else JSON snapshot."""
    if (APP_ROOT / "tracker.csv").is_file():
        try:
            from jobtool.core.dashboard import collect_dashboard_data
            from jobtool.io.layout import build_layout

            layout = build_layout(APP_ROOT)
            raw = collect_dashboard_data(layout, use_server_route=True)
            return _enrich_data(raw, data_source="local")
        except Exception:
            pass

    if pg_db.is_db_configured():
        try:
            snap = pg_db.load_snapshot_db()
            if snap:
                return _enrich_data(snap, data_source="neon")
        except Exception:
            pass

    if SNAPSHOT_FILE.is_file():
        snap = _load_json(SNAPSHOT_FILE)
        if snap:
            return _enrich_data(snap, data_source="snapshot")

    return {
        "generated_at": datetime.now().astimezone().isoformat(),
        "data_source": "empty",
        "kpis": {
            "active_applied": 0,
            "unique_companies": 0,
            "manual_apply": 0,
            "direct_matches": 0,
            "confirmed": 0,
            "replied": 0,
            "assessment_interview": 0,
            "rejected": 0,
            "skipped_total": 0,
        },
        "rows": [],
        "skipped_rows": [],
        "follow_ups": [],
        "recent_runs": [],
        "manual_queue": [],
        "charts": {"timeline": [], "by_status": [], "by_platform": [], "top_companies": [], "funnel": []},
    }


def write_snapshot(payload: dict[str, Any]) -> Path:
    if pg_db.is_db_configured():
        pg_db.save_snapshot_db(payload)
    _save_json_atomic(SNAPSHOT_FILE, payload)
    return SNAPSHOT_FILE


def resolve_resume_path(filename: str) -> Path | None:
    """Strictly allow single-segment ``.docx`` filenames inside trusted resume folders."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        return None
    if not filename.lower().endswith(".docx"):
        return None

    allowed_dirs: list[Path] = [SNAPSHOT_RESUMES_DIR]
    config_file = APP_ROOT / "config.json"
    if config_file.is_file():
        try:
            cfg = json.loads(config_file.read_text(encoding="utf-8"))
            out_dir = (cfg.get("resume") or {}).get("resume_output_folder")
            if out_dir:
                allowed_dirs.append(Path(out_dir).expanduser())
        except Exception:
            pass
    allowed_dirs.extend([APP_ROOT / "resume", APP_ROOT / "resume" / "tailored"])

    for d in allowed_dirs:
        try:
            base = d.resolve()
            cand = (base / filename).resolve()
            if cand.parent == base and cand.is_file():
                return cand
        except Exception:
            continue
    return None

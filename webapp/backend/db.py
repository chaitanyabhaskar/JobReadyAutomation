"""Neon PostgreSQL persistence layer for the JobTool dashboard.

Stores:
- ``dashboard_snapshots``: latest serialized dashboard payload (single row ``id = 1``).
- ``application_overrides``: user-edited status overrides & notes keyed by ``job_id``.

Uses ``psycopg`` v3 with ``DATABASE_URL`` (supports Neon's default
``sslmode=require`` and ``channel_binding=require`` connection strings without
modification). Never logs or prints ``DATABASE_URL``.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from typing import Any

log = logging.getLogger("jobtool.db")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS dashboard_snapshots (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    payload JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS application_overrides (
    job_id TEXT PRIMARY KEY,
    status TEXT,
    note TEXT,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""

_schema_ready_for: str | None = None


def database_url() -> str:
    return (os.environ.get("DATABASE_URL") or "").strip()


def is_db_configured() -> bool:
    url = database_url()
    return url.startswith(("postgres://", "postgresql://"))


def _connect():
    import psycopg

    url = database_url()
    if not url:
        raise RuntimeError("DATABASE_URL is not set.")
    return psycopg.connect(url, connect_timeout=10, autocommit=True)


def ensure_schema() -> None:
    global _schema_ready_for
    url = database_url()
    if not url or _schema_ready_for == url:
        return
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(_SCHEMA_SQL)
    _schema_ready_for = url


def save_snapshot_db(payload: dict[str, Any]) -> None:
    ensure_schema()
    encoded = json.dumps(payload, ensure_ascii=False)
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO dashboard_snapshots (id, payload, updated_at)
                VALUES (1, %s::jsonb, NOW())
                ON CONFLICT (id)
                DO UPDATE SET payload = EXCLUDED.payload, updated_at = NOW()
                """,
                (encoded,),
            )


def load_snapshot_db() -> dict[str, Any] | None:
    ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT payload, updated_at FROM dashboard_snapshots WHERE id = 1")
            row = cur.fetchone()
    if not row:
        return None
    payload, updated_at = row
    data = payload if isinstance(payload, dict) else json.loads(payload)
    if updated_at is not None and not data.get("synced_at"):
        data["synced_at"] = updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at)
    return data


def load_overrides_db() -> dict[str, dict[str, str]]:
    ensure_schema()
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT job_id, status, note, updated_at FROM application_overrides")
            rows = cur.fetchall()
    out: dict[str, dict[str, str]] = {}
    for job_id, st, note, updated_at in rows:
        out[str(job_id)] = {
            "status": str(st or ""),
            "note": str(note or ""),
            "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at or ""),
        }
    return out


def save_override_db(
    job_id: str,
    *,
    status: str | None = None,
    note: str | None = None,
) -> dict[str, str]:
    ensure_schema()
    now_iso = datetime.now().astimezone().isoformat()
    clean_status = status.strip().upper()[:40] if status is not None and status.strip() else None
    clean_note = note.strip()[:500] if note is not None else None
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO application_overrides (job_id, status, note, updated_at)
                VALUES (%s, %s, %s, NOW())
                ON CONFLICT (job_id) DO UPDATE SET
                    status = COALESCE(EXCLUDED.status, application_overrides.status),
                    note = COALESCE(EXCLUDED.note, application_overrides.note),
                    updated_at = NOW()
                RETURNING status, note, updated_at
                """,
                (job_id, clean_status, clean_note),
            )
            row = cur.fetchone()
    if row:
        return {
            "status": str(row[0] or ""),
            "note": str(row[1] or ""),
            "updated_at": row[2].isoformat() if hasattr(row[2], "isoformat") else now_iso,
        }
    return {"status": clean_status or "", "note": clean_note or "", "updated_at": now_iso}

"""Build a fresh dashboard snapshot and optionally push it to Render.

Usage:
    # Write local snapshot to webapp/snapshot/dashboard_data.json
    python scripts/sync_render_dashboard.py

    # Build snapshot AND push to deployed Render service
    $env:RENDER_DASHBOARD_URL="https://your-app.onrender.com"
    $env:DASHBOARD_SYNC_TOKEN="<token-from-render-env>"
    python scripts/sync_render_dashboard.py --push
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request
from pathlib import Path

APP_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = APP_ROOT / "src"
if str(APP_ROOT) not in sys.path:
    sys.path.insert(0, str(APP_ROOT))
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from webapp.backend.data_store import get_dashboard_payload, write_snapshot  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Snapshot & optionally sync JobTool dashboard to Neon/Render.")
    parser.add_argument("--db", action="store_true", help="Write snapshot directly into Neon Postgres (DATABASE_URL).")
    parser.add_argument("--push", action="store_true", help="POST snapshot to RENDER_DASHBOARD_URL/api/sync.")
    args = parser.parse_args(argv)

    payload = get_dashboard_payload()
    snap_path = write_snapshot(payload)
    print(f"Snapshot written: {snap_path} (rows={len(payload.get('rows') or [])})")

    from webapp.backend import db as pg_db
    if args.db:
        if not pg_db.is_db_configured():
            print("Set DATABASE_URL to sync directly to Neon Postgres.", file=sys.stderr)
            return 2
        pg_db.save_snapshot_db(payload)
        print("Neon Postgres sync OK.")

    if args.push:
        url = (os.environ.get("RENDER_DASHBOARD_URL") or "").strip().rstrip("/")
        token = (os.environ.get("DASHBOARD_SYNC_TOKEN") or "").strip()
        if not url or not token:
            print("Set RENDER_DASHBOARD_URL and DASHBOARD_SYNC_TOKEN to push.", file=sys.stderr)
            return 2
        req = urllib.request.Request(
            f"{url}/api/sync",
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            print(f"Render sync OK: HTTP {resp.status} {resp.read().decode('utf-8', errors='ignore')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

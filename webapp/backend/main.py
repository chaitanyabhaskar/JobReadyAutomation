"""FastAPI entrypoint serving the public portfolio + authenticated JobTool dashboard.

Routes:
- ``GET  /healthz``                          (public)
- ``GET  /api/public/portfolio``             (public — zero private data)
- ``POST /api/auth/login``                   (public — sets signed HttpOnly cookie)
- ``POST /api/auth/logout``                  (public — clears session cookie)
- ``GET  /api/auth/status``                  (public — reports auth_configured & authenticated bool)
- ``GET  /api/dashboard``                    (auth required)
- ``POST /api/applications/{job_id}/note``   (auth required)
- ``GET  /api/resume/{filename}``            (auth required, traversal-safe)
- ``POST /api/sync``                         (bearer ``DASHBOARD_SYNC_TOKEN`` required)
- ``GET  /*``                                (React SPA static build in ``webapp/backend/static``)
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from webapp.backend.auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    create_session_token,
    get_current_user,
    is_auth_configured,
    is_https_request,
    require_auth,
    verify_admin_login,
    verify_sync_token,
)
from webapp.backend import db as pg_db
from webapp.backend.data_store import (
    get_dashboard_payload,
    resolve_resume_path,
    save_override,
    write_snapshot,
)
from webapp.backend.portfolio_data import get_public_portfolio

STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="Chaitanya Portfolio & JobTool Command Center", version="1.0.0")


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=100)
    password: str = Field(..., min_length=1, max_length=200)


class ApplicationNoteRequest(BaseModel):
    status: str | None = Field(default=None, max_length=40)
    note: str | None = Field(default=None, max_length=500)


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if request.url.path.startswith("/api/") and not request.url.path.startswith("/api/public/"):
        response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok", "storage": "neon" if pg_db.is_db_configured() else "file"}


@app.get("/ping")
def ping() -> dict[str, str]:
    return {"status": "ok", "pong": "true", "storage": "neon" if pg_db.is_db_configured() else "file"}


# --- Public portfolio API (zero private info) ---


@app.get("/api/public/portfolio")
def public_portfolio() -> dict[str, Any]:
    return get_public_portfolio()


# --- Auth endpoints ---


@app.get("/api/auth/status")
def auth_status(request: Request) -> dict[str, Any]:
    user = get_current_user(request)
    return {
        "authenticated": bool(user),
        "username": user or "",
        "auth_configured": is_auth_configured(),
    }


@app.post("/api/auth/login")
def login(payload: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
    user = verify_admin_login(payload.username, payload.password)
    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid username or password.")
    token = create_session_token(user)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https_request(request),
        path="/",
    )
    return {"authenticated": True, "username": user}


@app.post("/api/auth/logout")
def logout(response: Response) -> dict[str, bool]:
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return {"ok": True}


# --- Protected dashboard API ---


@app.get("/api/dashboard")
def dashboard_data(_user: str = Depends(require_auth)) -> dict[str, Any]:
    return get_dashboard_payload()


@app.post("/api/applications/{job_id}/note")
def update_application_note(
    job_id: str,
    payload: ApplicationNoteRequest,
    _user: str = Depends(require_auth),
) -> dict[str, Any]:
    clean_id = job_id.strip()
    if not clean_id or len(clean_id) > 120:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid job_id.")
    entry = save_override(clean_id, status=payload.status, note=payload.note)
    return {"ok": True, "job_id": clean_id, "override": entry}


@app.get("/api/resume/{filename}")
def download_resume(filename: str, _user: str = Depends(require_auth)):
    target = resolve_resume_path(filename)
    if target is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Resume not found.")
    return FileResponse(
        path=target,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        filename=target.name,
    )


# --- Remote snapshot sync (Windows PC -> Render) ---


@app.post("/api/sync")
async def sync_snapshot(request: Request) -> dict[str, Any]:
    verify_sync_token(request)
    body = await request.json()
    if not isinstance(body, dict) or "rows" not in body or "kpis" not in body:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid dashboard snapshot payload.")
    write_snapshot(body)
    return {"ok": True, "rows": len(body.get("rows") or [])}


# --- React SPA static hosting ---

if (STATIC_DIR / "assets").is_dir():
    app.mount("/assets", StaticFiles(directory=STATIC_DIR / "assets"), name="assets")


@app.get("/{full_path:path}")
def serve_spa(full_path: str):
    if full_path.startswith("api/"):
        return JSONResponse({"detail": "Not found"}, status_code=404)
    if STATIC_DIR.is_dir():
        candidate = (STATIC_DIR / full_path).resolve()
        if full_path and candidate.is_relative_to(STATIC_DIR.resolve()) and candidate.is_file():
            return FileResponse(candidate)
        index_file = STATIC_DIR / "index.html"
        if index_file.is_file():
            return FileResponse(index_file)
    return JSONResponse(
        {
            "message": "Frontend build not found. Run `npm run build` in webapp/frontend.",
            "public_portfolio_api": "/api/public/portfolio",
        },
        status_code=200,
    )

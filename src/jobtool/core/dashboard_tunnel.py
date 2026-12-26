"""Persistent Cloudflare Tunnel supervisor for the live JobTool dashboard.

Runs:
1. The localhost-only dashboard HTTP server (``127.0.0.1:<port>``). HTTP Basic
   Auth is optional (enable with ``--require-auth`` / ``DASHBOARD_AUTH_PASS``;
   credentials are stored in ``state/dashboard_auth.json`` when enabled).
2. ``cloudflared`` (Cloudflare Tunnel client) pointing at ``http://127.0.0.1:<port>``:
   - Quick Tunnel mode (default, zero setup): parses ``https://<id>.trycloudflare.com``.
   - Token Tunnel mode (optional): if ``CLOUDFLARE_TUNNEL_TOKEN`` env var is set,
     passes it via ``TUNNEL_TOKEN`` env var (never argv or logs) for a fixed hostname.

Persists active tunnel metadata to ``logs/dashboard_tunnel.json`` and the bare
URL to ``logs/dashboard_url.txt`` (never stores plaintext passwords or tokens in
logs). Auto-restarts ``cloudflared`` with capped backoff if the connection drops.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets as py_secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from jobtool.core.dashboard import build_dashboard, create_dashboard_server
from jobtool.io.layout import Layout, build_layout

log = logging.getLogger("jobtool.tunnel")

_TRYCF_RE = re.compile(r"https://[a-z0-9][a-z0-9-]*\.trycloudflare\.com\b", re.IGNORECASE)
_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def find_cloudflared() -> str | None:
    """Locate the ``cloudflared`` binary on PATH or common Windows install dirs."""
    hit = shutil.which("cloudflared")
    if hit:
        return hit
    candidates: list[Path] = [
        Path(r"C:\Program Files\cloudflared\cloudflared.exe"),
        Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),
    ]
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        winget_pkgs = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        if winget_pkgs.is_dir():
            candidates.extend(winget_pkgs.glob("*cloudflared*/cloudflared.exe"))
        candidates.append(Path(local_app) / "cloudflared" / "cloudflared.exe")
    for p in candidates:
        if p.is_file():
            return str(p)
    return None


def extract_quick_tunnel_url(line: str) -> str | None:
    """Return the first ``https://*.trycloudflare.com`` URL in a log line, if any."""
    m = _TRYCF_RE.search(line or "")
    return m.group(0) if m else None


def ensure_dashboard_auth(layout: Layout) -> tuple[str, str]:
    """Load or generate HTTP Basic Auth ``(username, password)``.

    Precedence:
      1. ``DASHBOARD_AUTH_USER`` / ``DASHBOARD_AUTH_PASS`` environment variables.
      2. ``state/dashboard_auth.json`` (created once with a random token if absent).
    """
    env_user = (os.environ.get("DASHBOARD_AUTH_USER") or "").strip()
    env_pass = os.environ.get("DASHBOARD_AUTH_PASS") or ""
    if env_pass:
        return env_user or "jobtool", env_pass

    path = layout.dashboard_auth_json
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            u = str(data.get("username") or "jobtool").strip()
            p = str(data.get("password") or "")
            if u and p:
                return u, p
        except Exception:
            pass

    user = env_user or "jobtool"
    password = py_secrets.token_urlsafe(12)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(
            {
                "username": user,
                "password": password,
                "created_at": datetime.now().astimezone().isoformat(),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    tmp.replace(path)
    return user, password


def read_resume_output_folder(layout: Layout) -> str:
    """Best-effort lookup of ``resume.resume_output_folder`` from ``config.json``."""
    try:
        raw = json.loads(layout.config_path.read_text(encoding="utf-8"))
        return str((raw.get("resume") or {}).get("resume_output_folder") or "")
    except Exception:
        return ""


def write_tunnel_state(
    layout: Layout,
    *,
    url: str,
    mode: str,
    local_url: str,
    auth_enabled: bool,
    auth_user: str,
    cloudflared_pid: int | None,
    status: str,
) -> None:
    """Atomically write ``logs/dashboard_tunnel.json`` and ``logs/dashboard_url.txt``."""
    layout.logs_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "status": status,
        "url": url,
        "mode": mode,
        "local_url": local_url,
        "auth_enabled": auth_enabled,
        "auth_user": auth_user if auth_enabled else "",
        "pid": os.getpid(),
        "cloudflared_pid": cloudflared_pid,
        "updated_at": datetime.now().astimezone().isoformat(),
    }
    tmp = layout.dashboard_tunnel_json.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    tmp.replace(layout.dashboard_tunnel_json)
    if url:
        utmp = layout.dashboard_url_txt.with_suffix(".txt.tmp")
        utmp.write_text(url + "\n", encoding="utf-8")
        utmp.replace(layout.dashboard_url_txt)


def read_tunnel_state(layout: Layout) -> dict[str, Any]:
    path = layout.dashboard_tunnel_json
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _configure_tunnel_logger(layout: Layout) -> None:
    layout.logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = layout.logs_dir / "dashboard_tunnel.log"
    if not log.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
        fh = logging.FileHandler(log_path, encoding="utf-8")
        fh.setFormatter(fmt)
        log.addHandler(fh)
        if sys.stdout is not None:
            sh = logging.StreamHandler(sys.stdout)
            sh.setFormatter(fmt)
            log.addHandler(sh)
        log.setLevel(logging.INFO)


def _notify_url_changed(layout: Layout, url: str, *, auth_enabled: bool = False) -> None:
    """Best-effort WhatsApp notification with the new remote URL (never sends password)."""
    try:
        from jobtool.core.config_validator import Config_Validator
        from jobtool.core.notifier import Notifier

        cfg, sec = Config_Validator.load_and_validate(layout=layout)
        recipient = getattr(cfg, "whatsapp_recipient", "")
        if not recipient:
            return
        notifier = Notifier(cfg, sec, layout=layout)
        suffix = (
            "\n(Protected with Basic Auth — credentials in state/dashboard_auth.json)"
            if auth_enabled
            else ""
        )
        notifier.send_text(f"JobTool remote dashboard is live:\n{url}{suffix}")
    except Exception as exc:
        log.warning("Failed to send tunnel URL notification: %s", exc)


def run_dashboard_tunnel(
    layout: Layout | None = None,
    *,
    port: int = 8765,
    notify: bool = True,
    require_auth: bool = False,
) -> int:
    """Run the live dashboard + supervising ``cloudflared`` tunnel."""
    layout = layout if layout is not None else build_layout(create=True)
    _configure_tunnel_logger(layout)

    cf_bin = find_cloudflared()
    if not cf_bin:
        log.error("cloudflared executable not found. Install Cloudflare.cloudflared first.")
        return 2

    # Ensure static snapshot exists too.
    try:
        build_dashboard(layout)
    except Exception as exc:
        log.warning("Initial static dashboard build failed: %s", exc)

    auth_enabled = bool(require_auth or (os.environ.get("DASHBOARD_AUTH_PASS") or ""))
    if auth_enabled:
        auth_user, auth_password = ensure_dashboard_auth(layout)
    else:
        auth_user, auth_password = "", ""
    resume_out = read_resume_output_folder(layout)
    local_url = f"http://127.0.0.1:{port}"

    try:
        server = create_dashboard_server(
            layout,
            resume_output_folder=resume_out,
            host="127.0.0.1",
            port=port,
            auth_user=auth_user,
            auth_password=auth_password,
        )
    except OSError as exc:
        log.info("Port %d already in use (%s); assuming dashboard server is already running.", port, exc)
        return 0

    srv_thread = threading.Thread(target=server.serve_forever, name="jobtool-dashboard-http", daemon=True)
    srv_thread.start()
    if auth_enabled:
        log.info("Local dashboard server listening on %s/ (Basic Auth enabled, user=%s)", local_url, auth_user)
    else:
        log.info("Local dashboard server listening on %s/ (no sign-in)", local_url)

    token = (os.environ.get("CLOUDFLARE_TUNNEL_TOKEN") or "").strip()
    mode = "named" if token else "quick"
    fixed_url = (os.environ.get("CLOUDFLARE_TUNNEL_URL") or "").strip()
    last_url = str(read_tunnel_state(layout).get("url") or "")

    stop_event = threading.Event()
    proc_holder: list[subprocess.Popen[str] | None] = [None]

    def _stop(_sig: int, _frame: Any) -> None:
        stop_event.set()
        proc = proc_holder[0]
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _stop)
        except Exception:
            pass

    backoff = 5
    try:
        while not stop_event.is_set():
            env = os.environ.copy()
            if token:
                cmd = [cf_bin, "tunnel", "--no-autoupdate", "run"]
                env["TUNNEL_TOKEN"] = token
            else:
                cmd = [cf_bin, "tunnel", "--no-autoupdate", "--url", local_url]

            log.info("Starting cloudflared (%s mode) via %s", mode, cf_bin)
            proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=_CREATE_NO_WINDOW,
            )
            proc_holder[0] = proc
            current_url = fixed_url if token else ""
            if current_url:
                write_tunnel_state(
                    layout,
                    url=current_url,
                    mode=mode,
                    local_url=local_url + "/",
                    auth_enabled=auth_enabled,
                    auth_user=auth_user,
                    cloudflared_pid=proc.pid,
                    status="ONLINE",
                )
            else:
                write_tunnel_state(
                    layout,
                    url=last_url,
                    mode=mode,
                    local_url=local_url + "/",
                    auth_enabled=auth_enabled,
                    auth_user=auth_user,
                    cloudflared_pid=proc.pid,
                    status="CONNECTING",
                )

            started_at = time.monotonic()
            assert proc.stdout is not None
            for line in proc.stdout:
                if stop_event.is_set():
                    break
                text = line.strip()
                if not text:
                    continue
                if not token:
                    found = extract_quick_tunnel_url(text)
                    if found and found != current_url:
                        current_url = found
                        url_changed = current_url != last_url
                        last_url = current_url
                        write_tunnel_state(
                            layout,
                            url=current_url,
                            mode=mode,
                            local_url=local_url + "/",
                            auth_enabled=auth_enabled,
                            auth_user=auth_user,
                            cloudflared_pid=proc.pid,
                            status="ONLINE",
                        )
                        log.info("Remote dashboard URL ready: %s", current_url)
                        if notify and url_changed:
                            threading.Thread(
                                target=_notify_url_changed,
                                args=(layout, current_url),
                                kwargs={"auth_enabled": auth_enabled},
                                daemon=True,
                            ).start()
                elif "Registered tunnel connection" in text:
                    log.info("Named Cloudflare tunnel connected.")

            rc = proc.wait()
            proc_holder[0] = None
            if stop_event.is_set():
                break
            if time.monotonic() - started_at > 60:
                backoff = 5
            log.warning("cloudflared exited (rc=%s); restarting in %ds...", rc, backoff)
            write_tunnel_state(
                layout,
                url=last_url,
                mode=mode,
                local_url=local_url + "/",
                auth_enabled=auth_enabled,
                auth_user=auth_user,
                cloudflared_pid=None,
                status="RECONNECTING",
            )
            stop_event.wait(backoff)
            backoff = min(backoff * 2, 60)
    finally:
        proc = proc_holder[0]
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        write_tunnel_state(
            layout,
            url=last_url,
            mode=mode,
            local_url=local_url + "/",
            auth_enabled=auth_enabled,
            auth_user=auth_user,
            cloudflared_pid=None,
            status="STOPPED",
        )
        server.shutdown()
        server.server_close()
    return 0


__all__ = [
    "find_cloudflared",
    "extract_quick_tunnel_url",
    "ensure_dashboard_auth",
    "read_resume_output_folder",
    "write_tunnel_state",
    "read_tunnel_state",
    "run_dashboard_tunnel",
]

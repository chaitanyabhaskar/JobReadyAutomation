"""CLI entrypoint to keep the live JobTool dashboard exposed via Cloudflare Tunnel.

Usage:
    python -m jobtool.dashboard_tunnel                    # start server + cloudflared (Basic Auth on)
    python -m jobtool.dashboard_tunnel --no-notify        # do not send WhatsApp alert on new URL
    python -m jobtool.dashboard_tunnel --show-credentials # print Basic Auth username/password and exit
    python -m jobtool.dashboard_tunnel --status           # show active tunnel metadata and exit
"""

from __future__ import annotations

import argparse

from jobtool.core.dashboard_tunnel import (
    ensure_dashboard_auth,
    read_tunnel_state,
    run_dashboard_tunnel,
)
from jobtool.io.layout import build_layout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run JobTool dashboard over Cloudflare Tunnel.")
    parser.add_argument("--port", type=int, default=8765, help="Local port (default 8765).")
    parser.add_argument("--no-notify", action="store_true", help="Skip WhatsApp notification on URL change.")
    parser.add_argument("--require-auth", action="store_true", help="Enable HTTP Basic Auth for remote access.")
    parser.add_argument("--status", action="store_true", help="Print active tunnel status and exit.")
    parser.add_argument(
        "--show-credentials",
        action="store_true",
        help="Print dashboard Basic Auth credentials and exit.",
    )
    args = parser.parse_args(argv)

    layout = build_layout(create=True)
    if args.status:
        st = read_tunnel_state(layout)
        if not st:
            print("No tunnel state recorded yet.")
        else:
            for k, v in st.items():
                print(f"{k}: {v}")
        return 0
    if args.show_credentials:
        user, pwd = ensure_dashboard_auth(layout)
        print(f"username: {user}")
        print(f"password: {pwd}")
        print(f"file: {layout.dashboard_auth_json}")
        return 0

    return run_dashboard_tunnel(
        layout,
        port=args.port,
        notify=not args.no_notify,
        require_auth=args.require_auth,
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

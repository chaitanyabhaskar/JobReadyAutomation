"""CLI entrypoint to generate or serve the JobTool application dashboard.

Usage:
    python -m jobtool.dashboard             # builds logs/dashboard.html
    python -m jobtool.dashboard --open      # builds and opens in default browser
    python -m jobtool.dashboard --serve     # starts live server at http://127.0.0.1:8765/
    python -m jobtool.dashboard --tunnel    # serves live dashboard via Cloudflare Tunnel
"""

from __future__ import annotations

import argparse
import webbrowser

from jobtool.core.config_validator import Config_Validator, StartupError
from jobtool.core.dashboard import build_dashboard, serve_dashboard
from jobtool.io.layout import build_layout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build or serve the JobTool HTML dashboard.")
    parser.add_argument("--open", action="store_true", help="Open logs/dashboard.html in browser.")
    parser.add_argument("--serve", action="store_true", help="Serve live dashboard on 127.0.0.1.")
    parser.add_argument("--tunnel", action="store_true", help="Serve dashboard over Cloudflare Tunnel.")
    parser.add_argument("--require-auth", action="store_true", help="With --tunnel, enable HTTP Basic Auth.")
    parser.add_argument("--no-notify", action="store_true", help="With --tunnel, skip WhatsApp alert on URL change.")
    parser.add_argument("--port", type=int, default=8765, help="Port for --serve/--tunnel (default 8765).")
    args = parser.parse_args(argv)

    layout = build_layout(create=True)
    if args.tunnel:
        from jobtool.core.dashboard_tunnel import run_dashboard_tunnel

        return run_dashboard_tunnel(
            layout, port=args.port, notify=not args.no_notify, require_auth=args.require_auth
        )

    path = build_dashboard(layout)
    print(f"Dashboard written to: {path}")

    if args.serve:
        resume_out = ""
        try:
            cfg, _sec = Config_Validator.load_and_validate(layout=layout)
            resume_out = cfg.resume_output_folder
        except StartupError:
            pass
        if args.open:
            webbrowser.open(f"http://127.0.0.1:{args.port}/")
        serve_dashboard(layout, resume_output_folder=resume_out, port=args.port)
        return 0

    if args.open:
        webbrowser.open(path.resolve().as_uri())
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

"""CLI entrypoint for scanning LinkedIn Job Alert emails (read-only IMAP).

Usage:
    python -m jobtool.linkedin_alerts
    python -m jobtool.linkedin_alerts --days 14
"""

from __future__ import annotations

import argparse
import sys

from jobtool.core.config_validator import Config_Validator, StartupError
from jobtool.core.linkedin_alert_scanner import LinkedInAlertScanner
from jobtool.core.resume_tailor import Resume_Tailor
from jobtool.io.layout import build_layout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read LinkedIn Job Alert emails via IMAP (read-only), vet with Gemini, and tailor resumes."
    )
    parser.add_argument("--days", type=int, default=None, help="Lookback window in days.")
    args = parser.parse_args(argv)

    layout = build_layout(create=True)
    try:
        config, secrets = Config_Validator.load_and_validate(layout=layout)
    except StartupError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if not secrets.has_email:
        print("EMAIL_USER / EMAIL_PASSWORD are required.", file=sys.stderr)
        return 2

    if args.days is not None and args.days > 0:
        config.linkedin_alert_lookback_days = args.days

    from pathlib import Path
    tailor = Resume_Tailor(Path(config.base_resume_path).expanduser(), Path(config.resume_output_folder).expanduser())
    scanner = LinkedInAlertScanner(config, secrets, layout=layout, tailor=tailor)
    summary = scanner.scan()

    print("=== LinkedIn Alert Scan Summary ===")
    print(f"Emails scanned : {summary.emails_scanned}")
    print(f"Jobs parsed    : {summary.jobs_parsed}")
    print(f"Vetted matches : {len(summary.vetted)}")
    print(f"Skipped (seen/blocked/level/llm): {summary.skipped_seen}/{summary.skipped_blocked}/{summary.skipped_level}/{summary.skipped_llm}")
    for v in summary.vetted:
        print(f"  [{v.confidence:.2f}] {v.company} — {v.title} ({v.location}) | {v.url}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

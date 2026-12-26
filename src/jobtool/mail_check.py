"""CLI entrypoint for the read-only applied-mail checker.

Usage:
    python -m jobtool.mail_check
    python -m jobtool.mail_check --days 60 --no-tracker-sync
"""

from __future__ import annotations

import argparse
import sys

from jobtool.core.applied_mail_checker import AppliedMailChecker
from jobtool.core.config_validator import Config_Validator, StartupError
from jobtool.io.layout import build_layout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check INBOX/Sent/All Mail (read-only) for confirmations, replies, and rejections."
    )
    parser.add_argument("--days", type=int, default=None, help="Lookback window in days (overrides config).")
    parser.add_argument(
        "--no-tracker-sync",
        action="store_true",
        help="Do not advance tracker.csv statuses (report-only).",
    )
    args = parser.parse_args(argv)

    layout = build_layout(create=True)
    try:
        config, secrets = Config_Validator.load_and_validate(layout=layout)
    except StartupError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if not secrets.has_email:
        print(
            "EMAIL_USER / EMAIL_PASSWORD environment variables are required to check applied mail.",
            file=sys.stderr,
        )
        return 2

    if args.days is not None and args.days > 0:
        config.mail_check_lookback_days = args.days

    checker = AppliedMailChecker(
        config,
        secrets,
        layout=layout,
        sync_tracker_status=not args.no_tracker_sync,
    )
    summary = checker.check()

    print("=== Applied Mail Check Summary ===")
    print(f"Applications checked : {summary.checked_applications}")
    print(f"Messages scanned     : {summary.messages_scanned}")
    print(f"Confirmations found  : {summary.confirmed}")
    print(f"Viewed               : {summary.viewed}")
    print(f"Shortlisted          : {summary.shortlisted}")
    print(f"Assessments          : {summary.assessments}")
    print(f"Interviews           : {summary.interviews}")
    print(f"Human/any replies    : {summary.replied}")
    print(f"Rejections           : {summary.rejected}")
    print(f"No response yet      : {summary.no_response}")
    print(f"Follow-up eligible   : {summary.follow_up_eligible}")
    print(f"CSV report           : {summary.report_path}")
    print(f"State JSON           : {summary.state_path}")
    if summary.new_matches:
        print("\nNew matches found:")
        for company, title, category, subject in summary.new_matches[:25]:
            print(f"  [{category}] {company} — {title}: {subject}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

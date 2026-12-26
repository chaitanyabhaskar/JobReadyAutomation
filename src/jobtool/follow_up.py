"""CLI entrypoint for drafting (or sending) hirer follow-up emails.

Usage:
    # Safe default: check mail first, then generate drafts only (no email sent)
    python -m jobtool.follow_up --check

    # Explicitly send eligible follow-ups via SMTP (max 1 per company)
    python -m jobtool.follow_up --check --send --limit 5
"""

from __future__ import annotations

import argparse
import sys

from jobtool.core.applied_mail_checker import AppliedMailChecker
from jobtool.core.config_validator import Config_Validator, StartupError
from jobtool.core.follow_up_mailer import FollowUpMailer
from jobtool.io.layout import build_layout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Draft (default) or send polite, anti-spam follow-up emails to eligible hirers."
    )
    parser.add_argument("--check", action="store_true", help="Run AppliedMailChecker first.")
    parser.add_argument(
        "--send",
        action="store_true",
        help="Actually send follow-up emails over SMTP (default is draft-only).",
    )
    parser.add_argument("--limit", type=int, default=None, help="Max follow-ups this run.")
    parser.add_argument("--after-days", type=int, default=None, help="Min days since apply before following up.")
    parser.add_argument(
        "--no-imap-draft",
        action="store_true",
        help="Do not append drafts to Gmail's [Gmail]/Drafts folder.",
    )
    args = parser.parse_args(argv)

    layout = build_layout(create=True)
    try:
        config, secrets = Config_Validator.load_and_validate(layout=layout)
    except StartupError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if (args.check or args.send or not args.no_imap_draft) and not secrets.has_email:
        if args.check or args.send:
            print(
                "EMAIL_USER / EMAIL_PASSWORD environment variables are required.",
                file=sys.stderr,
            )
            return 2

    if args.check:
        summary = AppliedMailChecker(config, secrets, layout=layout).check()
        print(
            f"Mail check done: checked={summary.checked_applications} "
            f"confirmed={summary.confirmed} replied={summary.replied} "
            f"rejected={summary.rejected} eligible={summary.follow_up_eligible}"
        )

    mailer = FollowUpMailer(config, secrets, layout=layout)
    res = mailer.process(
        send=True if args.send else False,
        limit=args.limit,
        after_days=args.after_days,
        create_imap_draft=False if args.no_imap_draft else None,
    )

    print(f"=== Follow-Up Summary (mode={res.mode}) ===")
    print(f"Eligible : {res.eligible}")
    print(f"Drafted  : {res.drafted}")
    print(f"Sent     : {res.sent}")
    if res.skipped_reason_counts:
        print(f"Skipped  : {res.skipped_reason_counts}")
    for m in res.messages:
        print(f"  [{m.status}] {m.company} ({m.job_title}) -> {m.to_email} | {m.draft_path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

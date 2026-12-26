"""CLI entrypoint for the manual-apply assisted agent pipeline.

Usage:
    # Refresh queue from ATS + LinkedIn alerts + Naukri MANUAL_APPLY
    python -m jobtool.manual_apply --build-queue

    # Dry-run fill plan (no browser launched)
    python -m jobtool.manual_apply --limit 3 --dry-run

    # Agent pre-fill mode (fills verified fields, attaches tailored resume, saves screenshot)
    python -m jobtool.manual_apply --limit 3

    # Interactive review mode (keeps Chrome open so you can press Submit)
    python -m jobtool.manual_apply --limit 3 --wait

    # Auto-submit only when 0 unanswered fields and 0 CAPTCHAs detected
    python -m jobtool.manual_apply --limit 3 --submit

    # Mark a job manually submitted
    python -m jobtool.manual_apply --mark-submitted <job_id>
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from jobtool.core.config_validator import Config_Validator, StartupError
from jobtool.core.llm import GeminiClient
from jobtool.core.manual_apply_pipeline import ManualApplyPipeline
from jobtool.core.notifier import Notifier
from jobtool.core.resume_tailor import Resume_Tailor
from jobtool.io.layout import build_layout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Assisted manual-apply agent pipeline.")
    parser.add_argument("--build-queue", action="store_true", help="Only rebuild logs/manual_apply_queue.csv.")
    parser.add_argument("--limit", type=int, default=3, help="Max jobs to process this run.")
    parser.add_argument("--dry-run", action="store_true", help="Plan answers only (no browser).")
    parser.add_argument("--submit", action="store_true", help="Auto-submit ONLY if 0 unanswered and no CAPTCHA.")
    parser.add_argument("--wait", action="store_true", help="Pause interactively per tab for manual Submit.")
    parser.add_argument("--job-id", action="append", dest="job_ids", help="Process specific job_id(s).")
    parser.add_argument("--mark-submitted", default="", help="Mark a job_id as SUBMITTED in state + tracker.")
    parser.add_argument("--notify", action="store_true", help="Send summary to WhatsApp.")
    args = parser.parse_args(argv)

    layout = build_layout(create=True)
    try:
        config, secrets = Config_Validator.load_and_validate(layout=layout)
    except StartupError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    llm = GeminiClient() if getattr(config, "llm_enabled", True) else None
    tailor = Resume_Tailor(
        Path(config.base_resume_path).expanduser(),
        Path(config.resume_output_folder).expanduser(),
        llm=llm,
    )
    pipeline = ManualApplyPipeline(config, secrets, layout=layout, llm=llm, tailor=tailor)

    if args.mark_submitted:
        ok = pipeline.mark_status(args.mark_submitted, "SUBMITTED", note="marked via CLI")
        print(f"Marked {args.mark_submitted}: {'ok' if ok else 'not found'}")
        return 0 if ok else 1

    if args.build_queue:
        state = pipeline.sync_queue()
        queued = sum(1 for i in state.values() if i.status == "QUEUED")
        print(f"Queue rebuilt: total={len(state)} queued={queued} -> {layout.manual_apply_queue_csv}")
        return 0

    res = asyncio.run(
        pipeline.execute(
            limit=args.limit,
            dry_run=args.dry_run,
            submit=args.submit,
            wait_for_user=args.wait,
            job_ids=args.job_ids,
        )
    )
    print("=== Manual Apply Agent Pipeline Summary ===")
    print(f"Queued total    : {res.queued_total}")
    print(f"Processed       : {res.processed}")
    print(f"Submitted       : {res.submitted}")
    print(f"Prefilled/Review: {res.prefilled}")
    print(f"Planned (dry)   : {res.planned}")
    print(f"CAPTCHA blocked : {res.captcha_blocked}")
    print(f"Errors          : {res.errors}")
    for it in res.items:
        print(
            f"  [{it.status}] {it.company} — {it.title} ({it.job_id})\n"
            f"      URL       : {it.url}\n"
            f"      Filled    : {len(it.filled_fields)} | Unanswered: {it.unanswered_fields}\n"
            f"      Note      : {it.note}"
        )
        if it.screenshot_path:
            print(f"      Screenshot: {it.screenshot_path}")

    if args.notify and res.items:
        lines = [f"Manual-apply agent run ({res.processed} job(s)):"]
        for it in res.items:
            lines.append(
                f"- [{it.status}] {it.title} @ {it.company}\n"
                f"  filled={len(it.filled_fields)} unanswered={len(it.unanswered_fields)}\n"
                f"  {it.url}"
            )
        Notifier(config, secrets, layout=layout).send_text("\n".join(lines))

    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

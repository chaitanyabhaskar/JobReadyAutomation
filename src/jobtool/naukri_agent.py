"""Standalone CLI for the dedicated Naukri Q&A chatbot agent.

Usage:
    # Answer Q&A on a specific Naukri MANUAL_APPLY job
    python -m jobtool.naukri_agent --job-id 120525010837

    # Review-only (fills first question, pauses before clicking Save)
    python -m jobtool.naukri_agent --job-id 120525010837 --no-submit

    # Process up to 3 newest Naukri MANUAL_APPLY jobs
    python -m jobtool.naukri_agent --limit 3
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from jobtool.core.config_validator import Config_Validator, StartupError
from jobtool.core.llm import GeminiClient
from jobtool.core.manual_apply_pipeline import ManualApplyPipeline
from jobtool.core.resume_tailor import Resume_Tailor
from jobtool.io.layout import build_layout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Dedicated Naukri post-apply Q&A chatbot agent.")
    parser.add_argument("--job-id", action="append", dest="job_ids", help="Specific Naukri job_id(s).")
    parser.add_argument("--limit", type=int, default=3, help="Max Naukri manual jobs to process.")
    parser.add_argument("--no-submit", action="store_true", help="Fill without clicking Save/Submit.")
    parser.add_argument("--wait", action="store_true", help="Keep Chrome open per job for manual review.")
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
    state = pipeline.sync_queue()
    target_ids = args.job_ids or [
        j.job_id
        for j in sorted(state.values(), key=lambda x: x.updated_at, reverse=True)
        if j.source == "naukri_manual" and j.status in ("QUEUED", "PREFILLED_NEEDS_REVIEW")
    ][: args.limit]

    if not target_ids:
        print("No Naukri MANUAL_APPLY jobs waiting.")
        return 0

    res = asyncio.run(
        pipeline.execute(
            limit=len(target_ids),
            submit=not args.no_submit,
            naukri_submit=not args.no_submit,
            wait_for_user=args.wait,
            job_ids=target_ids,
        )
    )
    print("=== Naukri Q&A Agent Summary ===")
    print(f"Processed: {res.processed} | Submitted: {res.submitted} | Review: {res.prefilled} | CAPTCHA: {res.captcha_blocked} | Errors: {res.errors}")
    for it in res.items:
        print(
            f"  [{it.status}] {it.company} — {it.title} ({it.job_id})\n"
            f"      Filled    : {it.filled_fields}\n"
            f"      Unanswered: {it.unanswered_fields}\n"
            f"      Note      : {it.note}\n"
            f"      Screenshot: {it.screenshot_path}"
        )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

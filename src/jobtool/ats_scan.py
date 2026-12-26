"""CLI entrypoint for scanning public Greenhouse/Lever/Ashby product-company boards.

Usage:
    python -m jobtool.ats_scan
    python -m jobtool.ats_scan --days 14 --max-llm 40 --notify
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from jobtool.core.ats_scanner import AtsProductScanner
from jobtool.core.config_validator import Config_Validator, StartupError
from jobtool.core.llm import GeminiClient
from jobtool.core.notifier import Notifier
from jobtool.core.resume_tailor import Resume_Tailor
from jobtool.io.layout import build_layout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Scan public Greenhouse/Lever/Ashby APIs for fresh India product-company roles."
    )
    parser.add_argument("--days", type=int, default=None, help="Freshness window in days.")
    parser.add_argument("--max-llm", type=int, default=80, help="Max Gemini checks this scan.")
    parser.add_argument("--notify", action="store_true", help="Send vetted matches to WhatsApp.")
    args = parser.parse_args(argv)

    layout = build_layout(create=True)
    try:
        config, secrets = Config_Validator.load_and_validate(layout=layout)
    except StartupError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2

    if args.days is not None and args.days > 0:
        config.ats_max_job_age_days = args.days

    llm = GeminiClient() if getattr(config, "llm_enabled", True) else None
    tailor = Resume_Tailor(
        Path(config.base_resume_path).expanduser(),
        Path(config.resume_output_folder).expanduser(),
        llm=llm,
    )
    scanner = AtsProductScanner(config, llm=llm, tailor=tailor, layout=layout)
    summary = scanner.scan(max_llm_checks=args.max_llm)

    print("=== Public ATS Product-Company Scan Summary ===")
    print(f"Boards checked   : {summary.boards_checked} (ok: {summary.boards_ok})")
    print(f"India jobs found : {summary.india_jobs}")
    print(f"Gemini checked   : {summary.candidates_checked}")
    print(
        f"Skipped (seen/old/blocked/level/llm): "
        f"{summary.skipped_seen}/{summary.skipped_old}/{summary.skipped_blocked}/"
        f"{summary.skipped_level}/{summary.skipped_llm}"
    )
    print(f"Vetted matches   : {len(summary.vetted)}")
    for v in summary.vetted:
        print(
            f"  [{v.category} | {v.confidence:.2f}] {v.company} — {v.title} "
            f"({v.location}) | {v.url}"
        )
        if v.resume_path:
            print(f"      Tailored resume: {v.resume_path}")
    print(f"CSV log          : {summary.csv_path}")

    if args.notify and summary.vetted:
        lines = [f"Fresh direct product-company roles ({len(summary.vetted)}):"]
        for i, v in enumerate(summary.vetted, 1):
            lines.append(f"{i}. [{v.category}] {v.title} @ {v.company} ({v.location})\n{v.url}")
        Notifier(config, secrets, layout=layout).send_text("\n\n".join(lines))

    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

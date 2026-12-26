"""Unit tests for ManualApplyPipeline field resolution, safety, and queue sync."""

from __future__ import annotations

import asyncio
import csv
from pathlib import Path

from jobtool.core.manual_apply_pipeline import (
    ManualApplyPipeline,
    build_candidate_facts,
    resolve_form_field_answer,
)
from jobtool.core.models import (
    ApplicationRecord,
    Config,
    SearchPrefs,
    Secrets,
    Status,
)
from jobtool.core.tracker import Tracker
from jobtool.io.layout import Layout


def _make_config(tmp_path: Path) -> Config:
    return Config(
        platforms=["naukri"],
        search_preferences=SearchPrefs(keywords=["java"], locations=["India"], experience_years=3),
        daily_caps={"naukri": 10},
        recruiter_domains=["naukri.com"],
        phrase_patterns={"VIEWED": ["viewed"]},
        base_resume_path=str(tmp_path / "base.docx"),
        resume_output_folder=str(tmp_path / "out"),
        imap_host="imap.example.com",
        imap_port=993,
        blocked_companies=["Infor", "Infosys"],
        questionnaire_answers={
            "total_experience_years": "3",
            "notice_period": "30 days",
            "current_ctc_lpa": "20",
            "expected_ctc_lpa": "20",
            "willing_to_relocate": "Yes",
            "university": "MVGR College of Engineering",
            "graduation_year": "2023",
            "default_yes_no": "Yes",
        },
        candidate_name="Chaitanya Chalapaka",
        candidate_phone="+91 9000000000",
        candidate_linkedin="linkedin.com/in/chaitanya-bhaskar",
        candidate_github="github.com/chaitanyabhaskar",
    )


def test_resolve_form_field_answer_maps_facts_and_blocks_sensitive(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    sec = Secrets("me@example.com", "pw")
    facts = build_candidate_facts(cfg, sec)

    assert resolve_form_field_answer("First Name", facts=facts, questionnaire_answers=cfg.questionnaire_answers)[0] == "Chaitanya"
    assert resolve_form_field_answer("Last Name", facts=facts, questionnaire_answers=cfg.questionnaire_answers)[0] == "Chalapaka"
    assert resolve_form_field_answer("Email Address", field_type="email", facts=facts, questionnaire_answers=cfg.questionnaire_answers)[0] == "me@example.com"
    assert resolve_form_field_answer("Phone Number", field_type="tel", facts=facts, questionnaire_answers=cfg.questionnaire_answers)[0] == "+91 9000000000"
    assert resolve_form_field_answer("LinkedIn URL", facts=facts, questionnaire_answers=cfg.questionnaire_answers)[0] == "https://linkedin.com/in/chaitanya-bhaskar"
    assert resolve_form_field_answer("Current Company", facts=facts, questionnaire_answers=cfg.questionnaire_answers)[0] == "Infor"
    assert resolve_form_field_answer("Notice Period", facts=facts, questionnaire_answers=cfg.questionnaire_answers)[0] == "30 days"
    assert resolve_form_field_answer("University", facts=facts, questionnaire_answers=cfg.questionnaire_answers)[0] == "MVGR College of Engineering"
    assert resolve_form_field_answer("Year of graduation", facts=facts, questionnaire_answers=cfg.questionnaire_answers)[0] == "2023"
    # Sensitive / EEO / legal / visa must NEVER be auto-filled
    for blocked_lbl in (
        "Gender",
        "Race / Ethnicity",
        "Veteran Status",
        "Disability",
        "Do you require visa sponsorship?",
        "I agree to terms and privacy policy",
        "Please Review the NDA and indicate your agreement by typing your full name below",
    ):
        ans, _src = resolve_form_field_answer(blocked_lbl, required=True, facts=facts, questionnaire_answers=cfg.questionnaire_answers)
        assert ans is None, f"Expected {blocked_lbl!r} to stay blank, got {ans!r}"


def test_manual_apply_pipeline_queue_priority_and_dry_run(tmp_path: Path) -> None:
    layout = Layout(tmp_path).ensure_dirs()
    (tmp_path / "base.docx").write_bytes(b"PK\x03\x04fake")
    tracker = Tracker(layout)
    tracker.write(
        ApplicationRecord(
            "Generative AI Engineer", "Easemytrip", "naukri", "120525010837",
            "2026-12-23T10:45:00+05:30", Status.MANUAL_APPLY, "", False,
        )
    )
    with (layout.logs_dir / "ats_vetted_jobs.csv").open("w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["found_at", "provider", "category", "company", "job_id", "title", "location", "posted_at", "url", "confidence", "reason", "resume_path"])
        w.writerow(["2026-12-23T11:26:00+05:30", "ashby", "ai", "Sarvam", "ab_sarvam_1", "SDE 2", "Delhi", "2026-12-22T00:00:00+00:00", "https://jobs.ashbyhq.com/sarvam/1", "1.00", "fit", ""])
        w.writerow(["2026-12-23T11:26:00+05:30", "greenhouse", "saas", "Infosys", "gh_inf_1", "Dev", "India", "2026-12-22T00:00:00+00:00", "https://boards.greenhouse.io/inf/1", "1.00", "blocked", ""])

    pipeline = ManualApplyPipeline(_make_config(tmp_path), Secrets("me@example.com", "pw"), layout=layout, tracker=tracker, llm=None)
    state = pipeline.sync_queue()
    assert "ab_sarvam_1" in state
    assert "120525010837" in state
    assert "gh_inf_1" not in state  # blocked company excluded

    summary = asyncio.run(pipeline.execute(limit=2, dry_run=True))
    assert summary.planned == 2
    assert summary.items[0].job_id == "ab_sarvam_1"  # ATS priority 1 before Naukri manual 3
    assert layout.manual_apply_queue_csv.is_file()

    assert pipeline.mark_status("ab_sarvam_1", "SUBMITTED", note="done") is True
    assert tracker.has_applied("ab_sarvam_1") is True

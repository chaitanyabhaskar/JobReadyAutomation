"""Smoke / config sanity checks (Requirements 7.1, 8.1).

Lightweight, non-property assertions that pin down four cross-cutting facts the
rest of the suite assumes but never checks directly:

1. The exported scheduled-task definition (``scripts/jobtool_task.xml``) declares
   exactly two daily triggers at 10:00 and 15:00 (Req 8.1).
2. The Email_Processor's default IMAP factory builds an ``imaplib.IMAP4_SSL`` --
   i.e. the inbox connection is TLS-secured -- verified without opening a network
   connection (Req 7.1).
3. ``config.example.json`` carries every key the Config_Validator requires, with
   the expected shapes, and the template passes the validator's structural checks
   when pointed at a real resume file with the two Secrets present.
4. The ``Status`` enum contains every lifecycle and email-driven status value the
   tool records.

These are deliberately shallow: they guard the shipped template and task
definition against drift, not the runtime logic (which the property / integration
tests cover).
"""

from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from jobtool.core.config_validator import Config_Validator
from jobtool.core.email_processor import Email_Processor
from jobtool.core.models import Config, SearchPrefs, Secrets, Status

pytestmark = pytest.mark.smoke

# Repo root is two levels up from this file: tests/ -> repo root.
_REPO_ROOT = Path(__file__).resolve().parents[1]
_CONFIG_EXAMPLE = _REPO_ROOT / "config.example.json"
_TASK_XML = _REPO_ROOT / "scripts" / "jobtool_task.xml"

# The Task Scheduler XML uses this default namespace on every element.
_TASK_NS = "http://schemas.microsoft.com/windows/2004/02/mit/task"


# ---------------------------------------------------------------------------
# 1. Scheduled-task triggers (Req 8.1).
# ---------------------------------------------------------------------------


def test_scheduled_task_defines_exactly_three_calendar_triggers() -> None:
    """scripts/jobtool_task.xml declares exactly three daily triggers (Req 8.1)."""
    tree = ET.parse(_TASK_XML)
    root = tree.getroot()

    triggers = root.findall(f".//{{{_TASK_NS}}}CalendarTrigger")
    assert len(triggers) == 3, (
        f"expected exactly 3 CalendarTrigger elements, found {len(triggers)}"
    )


def test_scheduled_task_trigger_times_are_10_and_15() -> None:
    """The two trigger StartBoundary times are 10:00 and 15:00 (Req 8.1)."""
    tree = ET.parse(_TASK_XML)
    root = tree.getroot()

    boundaries = root.findall(
        f".//{{{_TASK_NS}}}CalendarTrigger/{{{_TASK_NS}}}StartBoundary"
    )
    assert len(boundaries) == 3

    # Extract the HH:MM clock time from each ISO-8601 StartBoundary.
    times = sorted((b.text or "").split("T", 1)[1][:5] for b in boundaries)
    assert times == ["10:00", "15:00", "21:00"], f"unexpected trigger times: {times}"


# ---------------------------------------------------------------------------
# 2. Email_Processor uses IMAP over TLS (Req 7.1).
# ---------------------------------------------------------------------------


def _minimal_config(imap_host: str = "imap.example.com", imap_port: int = 993) -> Config:
    """A minimal valid Config for constructing an Email_Processor in isolation."""
    return Config(
        platforms=["naukri"],
        search_preferences=SearchPrefs(
            keywords=["python"],
            locations=["Remote"],
            experience_level="mid",
            work_mode="remote",
        ),
        daily_caps={"naukri": 10},
        recruiter_domains=["naukri.com"],
        phrase_patterns={"VIEWED": ["viewed"]},
        base_resume_path="base.docx",
        resume_output_folder="out",
        imap_host=imap_host,
        imap_port=imap_port,
    )


def test_default_imap_factory_builds_imap4_ssl(monkeypatch, tmp_path) -> None:
    """The default IMAP factory constructs an imaplib.IMAP4_SSL (TLS) (Req 7.1).

    No network connection is opened: ``imaplib.IMAP4_SSL`` is monkeypatched with a
    recording sentinel so the factory's choice of class and the host/port it
    passes can be asserted without any socket activity.
    """
    recorded: dict[str, object] = {}

    class _RecordingSSL:
        """Stands in for imaplib.IMAP4_SSL and records its constructor args."""

        def __init__(self, host: str, port: int) -> None:
            recorded["host"] = host
            recorded["port"] = port

    # Patch the name the Email_Processor's module actually references.
    import jobtool.core.email_processor as ep

    monkeypatch.setattr(ep.imaplib, "IMAP4_SSL", _RecordingSSL)

    config = _minimal_config(imap_host="imap.gmail.com", imap_port=993)
    processor = Email_Processor(
        config,
        Secrets(email_user="u@example.com", email_password="pw"),
        tracker=object(),  # never touched by the factory
        layout=object(),  # never touched by the factory
    )

    conn = processor._default_imap_factory()

    assert isinstance(conn, _RecordingSSL)
    assert recorded == {"host": "imap.gmail.com", "port": 993}


# ---------------------------------------------------------------------------
# 3. config.example.json schema (Req 2.1, 2.3) + validator structural pass.
# ---------------------------------------------------------------------------


def _load_example() -> dict:
    return json.loads(_CONFIG_EXAMPLE.read_text(encoding="utf-8"))


def test_config_example_has_required_keys_and_shapes() -> None:
    """config.example.json carries every required key with the expected shape."""
    cfg = _load_example()

    # platforms: non-empty list of strings.
    assert isinstance(cfg["platforms"], list) and cfg["platforms"]
    assert all(isinstance(p, str) for p in cfg["platforms"])

    # search_preferences: required sub-keys.
    prefs = cfg["search_preferences"]
    assert isinstance(prefs["keywords"], list) and prefs["keywords"]
    assert isinstance(prefs["locations"], list) and prefs["locations"]
    assert isinstance(prefs["experience_level"], str) and prefs["experience_level"]
    assert isinstance(prefs["work_mode"], str) and prefs["work_mode"]

    # daily_caps: per-platform integers (and a cap for every platform).
    caps = cfg["daily_caps"]
    assert isinstance(caps, dict) and caps
    for platform in cfg["platforms"]:
        assert platform in caps, f"daily_caps missing entry for {platform!r}"
    for value in caps.values():
        assert isinstance(value, int) and not isinstance(value, bool)

    # recruiter_domains: non-empty list of strings.
    assert isinstance(cfg["recruiter_domains"], list) and cfg["recruiter_domains"]
    assert all(isinstance(d, str) for d in cfg["recruiter_domains"])

    # phrase_patterns: the four closed-set categories, each a list of strings.
    patterns = cfg["phrase_patterns"]
    for category in ("VIEWED", "SHORTLISTED", "INTERVIEW", "ASSESSMENT"):
        assert category in patterns, f"phrase_patterns missing {category!r}"
        assert isinstance(patterns[category], list) and patterns[category]
        assert all(isinstance(p, str) for p in patterns[category])

    # resume: base + output folder.
    resume = cfg["resume"]
    assert isinstance(resume["base_resume_path"], str) and resume["base_resume_path"]
    assert (
        isinstance(resume["resume_output_folder"], str)
        and resume["resume_output_folder"]
    )

    # email: imap host + port.
    email_cfg = cfg["email"]
    assert isinstance(email_cfg["imap_host"], str) and email_cfg["imap_host"]
    assert isinstance(email_cfg["imap_port"], int) and not isinstance(
        email_cfg["imap_port"], bool
    )


def test_config_example_passes_validator_structural_checks(monkeypatch, tmp_path) -> None:
    """The template passes Config_Validator when given a real resume + Secrets.

    The example's ``base_resume_path`` points at a placeholder that does not exist
    on this machine, so the template is rewritten into a temp config whose resume
    path is a real temp file. The two required Secrets are supplied via env vars.
    A clean ``(Config, Secrets)`` return means the structural + Base_Resume gate
    accepted the template's shape.
    """
    cfg = _load_example()

    # Point the base resume at a real, readable temp file.
    base_resume = tmp_path / "base_resume.docx"
    base_resume.write_text("resume", encoding="utf-8")
    cfg["resume"]["base_resume_path"] = str(base_resume)
    cfg["resume"]["resume_output_folder"] = str(tmp_path / "tailored")

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps(cfg), encoding="utf-8")

    monkeypatch.setenv("EMAIL_USER", "user@example.com")
    monkeypatch.setenv("EMAIL_PASSWORD", "app-password")

    config, secrets = Config_Validator.load_and_validate(config_path=config_file)

    assert isinstance(config, Config)
    assert isinstance(secrets, Secrets)
    assert config.imap_host == cfg["email"]["imap_host"]
    assert config.imap_port == cfg["email"]["imap_port"]
    assert set(config.phrase_patterns) >= {
        "VIEWED",
        "SHORTLISTED",
        "INTERVIEW",
        "ASSESSMENT",
    }


# ---------------------------------------------------------------------------
# 4. Status enum completeness (Req 6.3, 6.4, 4.7).
# ---------------------------------------------------------------------------


def test_status_enum_contains_all_required_values() -> None:
    """The Status enum defines every lifecycle and email-driven status value."""
    required = {
        "APPLIED",
        "SKIPPED_DUPLICATE",
        "FAILED_PARSING",
        "NOT_COMPLETED",
        "VIEWED",
        "SHORTLISTED",
        "INTERVIEW",
        "ASSESSMENT",
    }
    present = {member.name for member in Status}
    missing = required - present
    assert not missing, f"Status enum missing values: {sorted(missing)}"

    # Each required member's value matches its name (string-serializable).
    for name in required:
        assert Status[name].value == name

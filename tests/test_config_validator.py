"""Property test for the startup validation gate.

Feature: job-application-automation, Property 4: Startup validation gate

*For any* startup, ``Config_Validator.load_and_validate()`` succeeds (returning a
``(Config, Secrets)`` pair) *if and only if*:

    1. ``config.json`` is present and well-formed JSON (Req 3.2),
    2. every required config key is present and well-typed, both required
       Secrets (``EMAIL_USER`` / ``EMAIL_PASSWORD``) are available from the
       environment (Req 3.1), *and*
    3. the ``resume.base_resume_path`` refers to an existing readable file
       (Req 3.3).

Whenever any one of those conditions fails, the gate raises
:class:`StartupError` *before* returning a :class:`Config` -- it never returns a
partial result and never starts browser automation (the function neither imports
nor launches Playwright, so "no browser is launched" is witnessed by the raise
happening before any value is returned).

This test establishes a known-good baseline (a valid config dict + the two env
vars + a real temp Base_Resume file) and asserts it succeeds. It then uses
Hypothesis to inject exactly one defect per example, drawn from a closed set of
single-point defects, and asserts each defective startup raises
:class:`StartupError`.

**Validates: Requirements 3.2, 3.3, 3.4**
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.core.config_validator import (
    EMAIL_PASSWORD_ENV_VAR,
    EMAIL_USER_ENV_VAR,
    Config_Validator,
    StartupError,
)
from jobtool.core.models import Config, Secrets
from jobtool.io.logging_setup import clear_secrets


# ---------------------------------------------------------------------------
# Baseline builders: a known-good config dict + env vars + Base_Resume file.
# ---------------------------------------------------------------------------


def _valid_config_dict(
    base_resume_path: str,
    output_folder: str,
    *,
    platforms: list[str] | None = None,
    caps: list[int] | None = None,
    imap_port: int = 993,
    email_user: str = "person@example.com",
) -> dict:
    """Return a well-formed config dict that passes every validation check.

    The variable fields (``platforms`` / per-platform ``caps`` / ``imap_port`` /
    the credential value) let the property drive many distinct-but-valid
    baselines so a given defect is exercised across a broad input space rather
    than against one hard-coded fixture.
    """
    platforms = platforms or ["naukri", "linkedin"]
    caps = caps or [10] * len(platforms)
    return {
        "platforms": list(platforms),
        "search_preferences": {
            "keywords": ["python", "backend"],
            "locations": ["Bengaluru", "Remote"],
            "experience_level": "mid",
            "work_mode": "remote",
        },
        "daily_caps": {p: c for p, c in zip(platforms, caps)},
        "recruiter_domains": ["naukri.com", "linkedin.com"],
        "phrase_patterns": {
            "VIEWED": ["has viewed your"],
            "SHORTLISTED": ["shortlisted"],
            "INTERVIEW": ["interview"],
            "ASSESSMENT": ["assessment"],
        },
        "resume": {
            "base_resume_path": base_resume_path,
            "resume_output_folder": output_folder,
        },
        "email": {
            "imap_host": "imap.example.com",
            "imap_port": imap_port,
        },
    }


def _write_config(tmp_path: Path, data: dict) -> Path:
    """Write ``data`` to ``config.json`` under ``tmp_path`` and return its path."""
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(data), encoding="utf-8")
    return config_path


def _make_base_resume(tmp_path: Path) -> Path:
    """Create a real, readable Base_Resume file and return its path."""
    resume = tmp_path / "resume" / "base_resume.docx"
    resume.parent.mkdir(parents=True, exist_ok=True)
    resume.write_bytes(b"PK\x03\x04 fake-docx-bytes")
    return resume


def _set_valid_env(email_user: str = "person@example.com", email_password: str = "app-password-123") -> None:
    os.environ[EMAIL_USER_ENV_VAR] = email_user
    os.environ[EMAIL_PASSWORD_ENV_VAR] = email_password


def _clear_env() -> None:
    os.environ.pop(EMAIL_USER_ENV_VAR, None)
    os.environ.pop(EMAIL_PASSWORD_ENV_VAR, None)


# ---------------------------------------------------------------------------
# The closed set of single-point defects.
#
# Each defect is a function that mutates one of (config dict, env, resume file)
# so that exactly one of the three gate conditions fails. ``apply`` returns the
# possibly-mutated config dict; it may also edit the environment / filesystem as
# a side effect. Every mutation leaves the baseline otherwise valid, so the raise
# is attributable to the single injected defect.
# ---------------------------------------------------------------------------


class _Defect:
    def __init__(self, name, apply, *, delete_config_file=False):
        self.name = name
        self.apply = apply
        self.delete_config_file = delete_config_file


def _drop(d: dict, key: str) -> dict:
    d = copy.deepcopy(d)
    d.pop(key, None)
    return d


def _set(d: dict, key: str, value) -> dict:
    d = copy.deepcopy(d)
    d[key] = value
    return d


def _set_nested(d: dict, parent: str, key: str, value) -> dict:
    d = copy.deepcopy(d)
    d[parent][key] = value
    return d


def _drop_nested(d: dict, parent: str, key: str) -> dict:
    d = copy.deepcopy(d)
    d[parent].pop(key, None)
    return d


def _corrupt_first_cap(d: dict, value) -> dict:
    """Set the first configured platform's daily cap to an invalid ``value``."""
    d = copy.deepcopy(d)
    first = d["platforms"][0]
    d["daily_caps"][first] = value
    return d


def _drop_first_cap(d: dict) -> dict:
    """Remove the daily-cap entry for the first configured platform."""
    d = copy.deepcopy(d)
    first = d["platforms"][0]
    d["daily_caps"].pop(first, None)
    return d


# config.json presence / well-formedness (Req 3.2)
def _defect_missing_config_file(cfg):  # pragma: no cover - trivial
    return cfg


# Each entry is (name, mutator). Mutators receive the baseline config dict.
_DICT_DEFECTS = [
    # --- missing required top-level keys (Req 2.1/11.8 -> gate) ---
    ("missing_platforms", lambda c: _drop(c, "platforms")),
    ("missing_search_preferences", lambda c: _drop(c, "search_preferences")),
    ("missing_daily_caps", lambda c: _drop(c, "daily_caps")),
    ("missing_recruiter_domains", lambda c: _drop(c, "recruiter_domains")),
    ("missing_phrase_patterns", lambda c: _drop(c, "phrase_patterns")),
    ("missing_resume", lambda c: _drop(c, "resume")),
    ("missing_email", lambda c: _drop(c, "email")),
    ("missing_base_resume_path", lambda c: _drop_nested(c, "resume", "base_resume_path")),
    ("missing_resume_output_folder", lambda c: _drop_nested(c, "resume", "resume_output_folder")),
    ("missing_imap_host", lambda c: _drop_nested(c, "email", "imap_host")),
    ("missing_imap_port", lambda c: _drop_nested(c, "email", "imap_port")),
    # --- wrong-typed required keys ---
    ("platforms_wrong_type", lambda c: _set(c, "platforms", "naukri")),
    ("platforms_empty", lambda c: _set(c, "platforms", [])),
    ("search_preferences_wrong_type", lambda c: _set(c, "search_preferences", [])),
    ("daily_caps_wrong_type", lambda c: _set(c, "daily_caps", 5)),
    # Corrupt the first platform's cap to a non-int / negative value so the
    # defect is real regardless of which platforms the baseline drew.
    ("daily_caps_non_int", lambda c: _corrupt_first_cap(c, "ten")),
    ("daily_caps_negative", lambda c: _corrupt_first_cap(c, -1)),
    # Drop the cap entry for the first configured platform (Req 2.3: every
    # platform must have a cap). Guaranteed to leave at least one platform
    # uncovered because the baseline always has >=1 platform.
    ("daily_caps_missing_platform", lambda c: _drop_first_cap(c)),
    ("recruiter_domains_wrong_type", lambda c: _set(c, "recruiter_domains", {})),
    ("phrase_patterns_wrong_type", lambda c: _set(c, "phrase_patterns", [])),
    ("resume_wrong_type", lambda c: _set(c, "resume", "x")),
    ("email_wrong_type", lambda c: _set(c, "email", "x")),
    ("imap_port_wrong_type", lambda c: _set_nested(c, "email", "imap_port", "993")),
    ("imap_port_out_of_range", lambda c: _set_nested(c, "email", "imap_port", 70000)),
    ("imap_host_empty", lambda c: _set_nested(c, "email", "imap_host", "   ")),
    ("base_resume_path_empty", lambda c: _set_nested(c, "resume", "base_resume_path", "")),
]


@pytest.fixture(autouse=True)
def _isolation():
    """Clear the redaction registry and env between examples for isolation."""
    clear_secrets()
    _clear_env()
    yield
    clear_secrets()
    _clear_env()


# ---------------------------------------------------------------------------
# The property.
# ---------------------------------------------------------------------------


@pytest.mark.property
@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    defect=st.sampled_from(
        ["__none__", "missing_config_file", "malformed_json", "missing_email_user", "missing_email_password", "base_resume_missing"]
        + [name for name, _ in _DICT_DEFECTS]
    ),
    # Independent randomized-but-valid baseline dimensions. These never make the
    # baseline invalid on their own; they only broaden the input space so each
    # defect is injected against many distinct valid starting points.
    platforms=st.lists(
        st.sampled_from(["naukri", "linkedin", "indeed", "monster", "shine"]),
        min_size=1,
        max_size=5,
        unique=True,
    ),
    caps=st.lists(st.integers(min_value=0, max_value=100), min_size=5, max_size=5),
    imap_port=st.integers(min_value=1, max_value=65535),
    # Credential values must be storable in os.environ: on Windows an env var
    # cannot contain a NUL byte. Draw from printable, NUL-free characters so the
    # generated secret is a value the environment can actually hold (the point of
    # this test is the validation gate, not os.environ's byte constraints).
    email_user=st.text(
        alphabet=st.characters(min_codepoint=33, max_codepoint=126),
        min_size=3,
        max_size=40,
    ).map(lambda s: s + "@example.com"),
    email_password=st.text(
        alphabet=st.characters(min_codepoint=33, max_codepoint=126),
        min_size=1,
        max_size=32,
    ),
)
def test_startup_validation_gate(
    tmp_path_factory, defect, platforms, caps, imap_port, email_user, email_password
):
    """load_and_validate succeeds iff config + secrets + Base_Resume are all valid.

    Feature: job-application-automation, Property 4: Startup validation gate
    Validates: Requirements 3.2, 3.3, 3.4
    """
    clear_secrets()
    _clear_env()

    tmp_path = tmp_path_factory.mktemp("startup")
    resume = _make_base_resume(tmp_path)
    output_folder = str(tmp_path / "resume" / "tailored")
    baseline = _valid_config_dict(
        str(resume),
        output_folder,
        platforms=platforms,
        caps=caps[: len(platforms)],
        imap_port=imap_port,
        email_user=email_user,
    )

    try:
        # Start from a fully valid baseline, then inject exactly one defect.
        config_data = copy.deepcopy(baseline)
        _set_valid_env(email_user, email_password)
        config_path = _write_config(tmp_path, config_data)

        expect_success = False
        expect_no_email = False

        if defect == "__none__":
            # No defect: the baseline must succeed.
            expect_success = True

        elif defect == "missing_config_file":
            # Point at a path with no file on disk (Req 3.2 presence).
            config_path = tmp_path / "does-not-exist.json"

        elif defect == "malformed_json":
            # Present but not well-formed JSON (Req 3.2 well-formedness).
            config_path.write_text("{ not: valid json, ", encoding="utf-8")

        elif defect == "missing_email_user":
            # Email is OPTIONAL: a missing credential no longer aborts the Run.
            os.environ.pop(EMAIL_USER_ENV_VAR, None)
            expect_success = True
            expect_no_email = True

        elif defect == "missing_email_password":
            # Email is OPTIONAL: a missing credential no longer aborts the Run.
            os.environ.pop(EMAIL_PASSWORD_ENV_VAR, None)
            expect_success = True
            expect_no_email = True

        elif defect == "base_resume_missing":
            # Config references a Base_Resume that does not exist (Req 3.3).
            config_data = _set_nested(
                config_data, "resume", "base_resume_path", str(tmp_path / "no_resume.docx")
            )
            config_path = _write_config(tmp_path, config_data)

        else:
            # One of the config-dict defects (missing / wrong-typed key).
            mutator = dict(_DICT_DEFECTS)[defect]
            config_data = mutator(config_data)
            config_path = _write_config(tmp_path, config_data)

        if expect_success:
            config, secrets = Config_Validator.load_and_validate(config_path=config_path)
            assert isinstance(config, Config)
            assert isinstance(secrets, Secrets)
            assert config.base_resume_path == str(resume)
            assert config.platforms == list(platforms)
            if expect_no_email:
                # Email tracking is disabled when a credential is absent.
                assert secrets.has_email is False
            else:
                assert secrets.email_user == email_user
                assert secrets.email_password == email_password
                assert secrets.has_email is True
        else:
            # The gate must raise StartupError and return nothing.
            with pytest.raises(StartupError):
                Config_Validator.load_and_validate(config_path=config_path)
    finally:
        _clear_env()
        clear_secrets()

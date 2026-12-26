"""Config_Validator: the startup validation gate (Requirements 2.1, 2.3, 3.1-3.4, 11.1, 11.8).

This module loads and validates ``config.json`` and the required Secrets *before*
any browser automation can start. It is the single gate described in the design's
"Validate before acting" principle: validation runs entirely before the
Session_Manager / Scraper_Engine are constructed.

Contract (see design.md -> Config_Validator and Correctness Property 4):

    Config_Validator.load_and_validate() -> tuple[Config, Secrets]

succeeds *if and only if*:

    1. ``config.json`` is present and well-formed JSON (Req 3.2).
    2. All required config keys are present and well-typed (Req 2.1, 2.3, 11.8):
       ``platforms``, ``search_preferences`` (keywords, locations,
       experience_level, work_mode), ``daily_caps`` (per-platform ints),
       ``recruiter_domains``, ``phrase_patterns``, ``resume.base_resume_path``,
       ``resume.resume_output_folder``, ``email.imap_host``, ``email.imap_port``.
    3. Both required Secrets (``EMAIL_USER`` / ``EMAIL_PASSWORD``) are available
       from the environment or a secure local profile -- never from
       ``config.json`` (Req 3.1).
    4. The Base_Resume path refers to an existing, readable file (Req 3.3, 11.1).

On *any* failure the error is logged (with Secret values redacted) and a
:class:`StartupError` is raised *before* returning (Req 3.4). The caller is
responsible for dispatching the config-error alert and for ensuring no browser
automation starts; this module never launches a browser.

Secrets are registered with the redaction registry
(:mod:`jobtool.io.logging_setup`) as soon as they are read so that they can never
appear in any subsequent log line or notification.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

from jobtool.core.models import Config, SearchPrefs, Secrets
from jobtool.io.layout import Layout, build_layout
from jobtool.io.logging_setup import register_secret, register_secret_values

log = logging.getLogger("jobtool")

#: Environment variable names for the two required Secrets (Req 3.1).
EMAIL_USER_ENV_VAR = "EMAIL_USER"
EMAIL_PASSWORD_ENV_VAR = "EMAIL_PASSWORD"


class StartupError(Exception):
    """Raised when startup validation fails (Req 3.4).

    Signals that a required configuration value or Secret is missing/invalid, or
    that the Base_Resume path does not refer to an existing readable file. The
    Run entrypoint catches this, dispatches a config-error alert, and exits
    before any browser automation starts.
    """


class Config_Validator:
    """Loads and validates ``config.json`` and required Secrets (the startup gate)."""

    @staticmethod
    def load_and_validate(
        config_path: str | os.PathLike[str] | None = None,
        *,
        layout: Layout | None = None,
    ) -> tuple[Config, Secrets]:
        """Validate config + secrets + Base_Resume and return ``(Config, Secrets)``.

        Args:
            config_path: Explicit path to ``config.json``. When omitted, the path
                is resolved via :mod:`jobtool.io.layout`. An explicit path is
                primarily useful for tests.
            layout: Optional pre-built :class:`Layout` used to resolve the default
                ``config.json`` path when ``config_path`` is not supplied.

        Returns:
            A ``(Config, Secrets)`` tuple when every check passes.

        Raises:
            StartupError: On any validation failure. The error is logged (with
                Secret values redacted) before this is raised, and no browser
                automation is started.
        """
        # Load secrets first and register them for redaction, so that any error
        # logged below cannot leak a Secret value.
        secrets = Config_Validator._load_secrets()

        resolved_path = Config_Validator._resolve_config_path(config_path, layout)
        raw = Config_Validator._load_config_file(resolved_path)
        config = Config_Validator._build_config(raw, resolved_path)
        Config_Validator._validate_base_resume(config.base_resume_path)

        log.info("Startup validation succeeded for config at %s", str(resolved_path))
        return config, secrets

    # ------------------------------------------------------------------
    # Secrets (Req 3.1)
    # ------------------------------------------------------------------

    @staticmethod
    def _load_secrets() -> Secrets:
        """Read the required Secrets from the environment and register redaction.

        Secrets are read from environment variables only (a secure local profile
        would populate the same variables). They are *never* read from
        ``config.json`` (Req 3.1). Each value is registered with the redaction
        registry the moment it is read so it cannot appear in any later log line
        (Req 3.5).
        """
        email_user = os.environ.get(EMAIL_USER_ENV_VAR)
        email_password = os.environ.get(EMAIL_PASSWORD_ENV_VAR)

        # Register whatever was found immediately, before any failure is logged.
        register_secret(email_user)
        register_secret(email_password)
        register_secret(os.environ.get("GEMINI_API_KEY"))
        register_secret(os.environ.get("GOOGLE_API_KEY"))

        # Email tracking is OPTIONAL. When either credential is missing, the Run
        # proceeds without it: the Email_Processor is skipped (the entrypoint
        # checks ``Secrets.has_email``) so a user without an IMAP App Password
        # still gets job applications and WhatsApp notifications. Missing
        # credentials are logged (not fatal); only a validation hard-failure
        # aborts the Run.
        missing = [
            name
            for name, value in (
                (EMAIL_USER_ENV_VAR, email_user),
                (EMAIL_PASSWORD_ENV_VAR, email_password),
            )
            if value is None or not str(value).strip()
        ]
        if missing:
            log.warning(
                "Email credential(s) not set (%s); email response tracking will be "
                "skipped for this Run. Set them as environment variables to enable it.",
                ", ".join(missing),
            )

        secrets = Secrets(
            email_user=email_user or "",
            email_password=email_password or "",
        )
        # Register via the dataclass helper too (defensive; idempotent).
        register_secret_values(secrets)
        return secrets

    # ------------------------------------------------------------------
    # config.json loading (Req 3.2)
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_config_path(
        config_path: str | os.PathLike[str] | None,
        layout: Layout | None,
    ) -> Path:
        if config_path is not None:
            return Path(config_path).expanduser()
        if layout is None:
            layout = build_layout()
        return layout.config_path

    @staticmethod
    def _load_config_file(path: Path) -> dict[str, Any]:
        """Read and JSON-parse ``config.json`` (Req 3.2: present + well-formed)."""
        if not path.exists():
            Config_Validator._fail(f"Config file not found: {path}")
        if not path.is_file():
            Config_Validator._fail(f"Config path is not a file: {path}")
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            Config_Validator._fail(f"Config file is not readable: {path} ({exc})")
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            Config_Validator._fail(f"Config file is not well-formed JSON: {path} ({exc})")
        if not isinstance(data, dict):
            Config_Validator._fail(
                f"Config file must contain a JSON object at the top level: {path}"
            )
        return data

    # ------------------------------------------------------------------
    # config.json validation + mapping to Config (Req 2.1, 2.3, 11.8)
    # ------------------------------------------------------------------

    @staticmethod
    def _build_config(raw: dict[str, Any], path: Path) -> Config:
        """Validate required keys/types and map the raw dict to :class:`Config`."""
        platforms = Config_Validator._require_str_list(raw, "platforms", allow_empty=False)
        search_preferences = Config_Validator._build_search_prefs(raw)
        daily_caps = Config_Validator._build_daily_caps(raw, platforms)
        recruiter_domains = Config_Validator._require_str_list(
            raw, "recruiter_domains", allow_empty=False
        )
        phrase_patterns = Config_Validator._build_phrase_patterns(raw)

        resume = Config_Validator._require_object(raw, "resume")
        base_resume_path = Config_Validator._require_nonempty_str(
            resume, "base_resume_path", parent="resume"
        )
        resume_output_folder = Config_Validator._require_nonempty_str(
            resume, "resume_output_folder", parent="resume"
        )

        email = Config_Validator._require_object(raw, "email")
        imap_host = Config_Validator._require_nonempty_str(
            email, "imap_host", parent="email"
        )
        imap_port = Config_Validator._require_int(email, "imap_port", parent="email")
        if imap_port <= 0 or imap_port > 65535:
            Config_Validator._fail(
                f"'email.imap_port' must be a valid TCP port (1-65535), got {imap_port}"
            )

        # Optional WhatsApp Web recipient (chat/contact name). Not required.
        whatsapp_recipient = raw.get("whatsapp_recipient", "")
        if not isinstance(whatsapp_recipient, str):
            Config_Validator._fail("'whatsapp_recipient' must be a string")

        # Optional Q&A chatbot answers (string -> string). Not required.
        qa = raw.get("questionnaire_answers", {})
        if not isinstance(qa, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in qa.items()
        ):
            Config_Validator._fail("'questionnaire_answers' must be an object of string->string")

        # Optional LLM / targeting settings (all with safe defaults).
        llm_enabled = raw.get("llm_enabled", True)
        if not isinstance(llm_enabled, bool):
            Config_Validator._fail("'llm_enabled' must be a boolean")
        conf = raw.get("confidence_threshold", 0.7)
        if isinstance(conf, bool) or not isinstance(conf, (int, float)) or not (0.0 <= float(conf) <= 1.0):
            Config_Validator._fail("'confidence_threshold' must be a number in [0.0, 1.0]")
        candidate_profile = raw.get("candidate_profile", "")
        if not isinstance(candidate_profile, str):
            Config_Validator._fail("'candidate_profile' must be a string")
        target_companies = raw.get("target_companies", [])
        if not isinstance(target_companies, list) or not all(isinstance(x, str) for x in target_companies):
            Config_Validator._fail("'target_companies' must be a list of strings")
        target_company_urls = raw.get("target_company_urls", {})
        if not isinstance(target_company_urls, dict) or not all(
            isinstance(k, str) and isinstance(url, str) for k, url in target_company_urls.items()
        ):
            Config_Validator._fail("'target_company_urls' must be an object of string->string")
        update_profile_resume = raw.get("update_profile_resume", True)
        if not isinstance(update_profile_resume, bool):
            Config_Validator._fail("'update_profile_resume' must be a boolean")

        # Optional anti-spam / company-cap / mail-check / follow-up settings.
        max_applications_per_company = Config_Validator._optional_nonneg_int_root(
            raw, "max_applications_per_company", default=1
        )
        company_cooldown_days = Config_Validator._optional_nonneg_int_root(
            raw, "company_cooldown_days", default=30
        )
        skip_previously_evaluated = Config_Validator._optional_bool(
            raw, "skip_previously_evaluated", default=True
        )
        max_required_experience_years = Config_Validator._optional_nonneg_int_root(
            raw, "max_required_experience_years", default=5
        )
        blocked_title_keywords = Config_Validator._optional_str_list(
            raw, "blocked_title_keywords", default=[]
        )
        blocked_companies = Config_Validator._optional_str_list(
            raw, "blocked_companies", default=[]
        )

        mail_check_enabled = Config_Validator._optional_bool(
            raw, "mail_check_enabled", default=True
        )
        mail_check_lookback_days = Config_Validator._optional_nonneg_int_root(
            raw, "mail_check_lookback_days", default=60
        )
        mail_check_folders = Config_Validator._optional_str_list(
            raw,
            "mail_check_folders",
            default=["INBOX", "[Gmail]/Sent Mail"],
        )

        follow_up_enabled = Config_Validator._optional_bool(
            raw, "follow_up_enabled", default=True
        )
        follow_up_auto_send = Config_Validator._optional_bool(
            raw, "follow_up_auto_send", default=False
        )
        follow_up_after_days = Config_Validator._optional_nonneg_int_root(
            raw, "follow_up_after_days", default=7
        )
        follow_up_max_age_days = Config_Validator._optional_nonneg_int_root(
            raw, "follow_up_max_age_days", default=30
        )
        follow_up_max_per_run = Config_Validator._optional_nonneg_int_root(
            raw, "follow_up_max_per_run", default=5
        )
        follow_up_create_imap_draft = Config_Validator._optional_bool(
            raw, "follow_up_create_imap_draft", default=True
        )
        smtp_host = Config_Validator._optional_str(
            raw, "smtp_host", default="smtp.gmail.com"
        )
        smtp_port = Config_Validator._optional_nonneg_int_root(
            raw, "smtp_port", default=465
        )
        if smtp_port <= 0 or smtp_port > 65535:
            Config_Validator._fail(
                f"'smtp_port' must be a valid TCP port (1-65535), got {smtp_port}"
            )
        candidate_name = Config_Validator._optional_str(raw, "candidate_name", default="")
        candidate_phone = Config_Validator._optional_str(raw, "candidate_phone", default="")
        candidate_linkedin = Config_Validator._optional_str(raw, "candidate_linkedin", default="")
        candidate_github = Config_Validator._optional_str(raw, "candidate_github", default="")
        linkedin_alerts_enabled = Config_Validator._optional_bool(
            raw, "linkedin_alerts_enabled", default=True
        )
        linkedin_alert_lookback_days = Config_Validator._optional_nonneg_int_root(
            raw, "linkedin_alert_lookback_days", default=7
        )
        ats_scan_enabled = Config_Validator._optional_bool(
            raw, "ats_scan_enabled", default=True
        )
        ats_max_job_age_days = Config_Validator._optional_nonneg_int_root(
            raw, "ats_max_job_age_days", default=14
        )
        ats_max_vetted_per_run = Config_Validator._optional_nonneg_int_root(
            raw, "ats_max_vetted_per_run", default=10
        )
        manual_apply_auto_run = Config_Validator._optional_bool(
            raw, "manual_apply_auto_run", default=False
        )
        manual_apply_max_per_run = Config_Validator._optional_nonneg_int_root(
            raw, "manual_apply_max_per_run", default=3
        )
        naukri_qa_auto_submit = Config_Validator._optional_bool(
            raw, "naukri_qa_auto_submit", default=True
        )

        return Config(
            platforms=platforms,
            search_preferences=search_preferences,
            daily_caps=daily_caps,
            recruiter_domains=recruiter_domains,
            phrase_patterns=phrase_patterns,
            base_resume_path=base_resume_path,
            resume_output_folder=resume_output_folder,
            imap_host=imap_host,
            imap_port=imap_port,
            whatsapp_recipient=whatsapp_recipient,
            questionnaire_answers=qa,
            llm_enabled=llm_enabled,
            confidence_threshold=float(conf),
            candidate_profile=candidate_profile,
            target_companies=list(target_companies),
            target_company_urls={str(k): str(url) for k, url in target_company_urls.items()},
            update_profile_resume=update_profile_resume,
            max_applications_per_company=max_applications_per_company,
            company_cooldown_days=company_cooldown_days,
            skip_previously_evaluated=skip_previously_evaluated,
            max_required_experience_years=max_required_experience_years,
            blocked_title_keywords=blocked_title_keywords,
            blocked_companies=blocked_companies,
            mail_check_enabled=mail_check_enabled,
            mail_check_lookback_days=mail_check_lookback_days,
            mail_check_folders=mail_check_folders,
            follow_up_enabled=follow_up_enabled,
            follow_up_auto_send=follow_up_auto_send,
            follow_up_after_days=follow_up_after_days,
            follow_up_max_age_days=follow_up_max_age_days,
            follow_up_max_per_run=follow_up_max_per_run,
            follow_up_create_imap_draft=follow_up_create_imap_draft,
            smtp_host=smtp_host,
            smtp_port=smtp_port,
            candidate_name=candidate_name,
            candidate_phone=candidate_phone,
            candidate_linkedin=candidate_linkedin,
            candidate_github=candidate_github,
            linkedin_alerts_enabled=linkedin_alerts_enabled,
            linkedin_alert_lookback_days=linkedin_alert_lookback_days,
            ats_scan_enabled=ats_scan_enabled,
            ats_max_job_age_days=ats_max_job_age_days,
            ats_max_vetted_per_run=ats_max_vetted_per_run,
            manual_apply_auto_run=manual_apply_auto_run,
            manual_apply_max_per_run=manual_apply_max_per_run,
            naukri_qa_auto_submit=naukri_qa_auto_submit,
        )

    @staticmethod
    def _build_search_prefs(raw: dict[str, Any]) -> SearchPrefs:
        prefs = Config_Validator._require_object(raw, "search_preferences")
        keywords = Config_Validator._require_str_list(
            prefs, "keywords", parent="search_preferences", allow_empty=False
        )
        locations = Config_Validator._require_str_list(
            prefs, "locations", parent="search_preferences", allow_empty=False
        )
        experience_level = Config_Validator._require_nonempty_str(
            prefs, "experience_level", parent="search_preferences"
        )
        work_mode = Config_Validator._require_nonempty_str(
            prefs, "work_mode", parent="search_preferences"
        )
        # Optional numeric filters (default 0 = not applied).
        experience_years = Config_Validator._optional_nonneg_int(
            prefs, "experience_years"
        )
        max_job_age_days = Config_Validator._optional_nonneg_int(
            prefs, "max_job_age_days"
        )
        return SearchPrefs(
            keywords=keywords,
            locations=locations,
            experience_level=experience_level,
            work_mode=work_mode,
            experience_years=experience_years,
            max_job_age_days=max_job_age_days,
        )

    @staticmethod
    def _build_daily_caps(raw: dict[str, Any], platforms: list[str]) -> dict[str, int]:
        """Validate ``daily_caps`` as a per-platform map of non-negative ints (Req 2.3)."""
        caps_obj = Config_Validator._require_object(raw, "daily_caps")
        caps: dict[str, int] = {}
        for key, value in caps_obj.items():
            # bool is a subclass of int; reject it explicitly.
            if isinstance(value, bool) or not isinstance(value, int):
                Config_Validator._fail(
                    f"'daily_caps.{key}' must be an integer, got {type(value).__name__}"
                )
            if value < 0:
                Config_Validator._fail(
                    f"'daily_caps.{key}' must be non-negative, got {value}"
                )
            caps[key] = value
        # Every configured platform must have a cap defined (Req 2.3).
        missing = [p for p in platforms if p not in caps]
        if missing:
            Config_Validator._fail(
                f"'daily_caps' is missing an entry for platform(s): {', '.join(missing)}"
            )
        return caps

    @staticmethod
    def _build_phrase_patterns(raw: dict[str, Any]) -> dict[str, list[str]]:
        patterns_obj = Config_Validator._require_object(raw, "phrase_patterns")
        if not patterns_obj:
            Config_Validator._fail("'phrase_patterns' must not be empty")
        patterns: dict[str, list[str]] = {}
        for category, phrases in patterns_obj.items():
            if not isinstance(phrases, list) or not all(
                isinstance(p, str) for p in phrases
            ):
                Config_Validator._fail(
                    f"'phrase_patterns.{category}' must be a list of strings"
                )
            patterns[category] = list(phrases)
        return patterns

    # ------------------------------------------------------------------
    # Base_Resume gate (Req 3.3, 11.1)
    # ------------------------------------------------------------------

    @staticmethod
    def _validate_base_resume(base_resume_path: str) -> None:
        """Verify the Base_Resume path exists and is a readable file (Req 3.3, 11.1)."""
        path = Path(base_resume_path).expanduser()
        if not path.exists():
            Config_Validator._fail(f"Base_Resume file does not exist: {path}")
        if not path.is_file():
            Config_Validator._fail(f"Base_Resume path is not a file: {path}")
        if not os.access(path, os.R_OK):
            Config_Validator._fail(f"Base_Resume file is not readable: {path}")

    # ------------------------------------------------------------------
    # Typed-key helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _require_object(raw: dict[str, Any], key: str) -> dict[str, Any]:
        if key not in raw:
            Config_Validator._fail(f"Missing required config key: '{key}'")
        value = raw[key]
        if not isinstance(value, dict):
            Config_Validator._fail(f"'{key}' must be a JSON object")
        return value

    @staticmethod
    def _require_str_list(
        obj: dict[str, Any],
        key: str,
        *,
        parent: str | None = None,
        allow_empty: bool = True,
    ) -> list[str]:
        full_key = f"{parent}.{key}" if parent else key
        if key not in obj:
            Config_Validator._fail(f"Missing required config key: '{full_key}'")
        value = obj[key]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            Config_Validator._fail(f"'{full_key}' must be a list of strings")
        if not allow_empty and len(value) == 0:
            Config_Validator._fail(f"'{full_key}' must not be empty")
        return list(value)

    @staticmethod
    def _require_nonempty_str(
        obj: dict[str, Any], key: str, *, parent: str | None = None
    ) -> str:
        full_key = f"{parent}.{key}" if parent else key
        if key not in obj:
            Config_Validator._fail(f"Missing required config key: '{full_key}'")
        value = obj[key]
        if not isinstance(value, str) or not value.strip():
            Config_Validator._fail(f"'{full_key}' must be a non-empty string")
        return value

    @staticmethod
    def _optional_nonneg_int(obj: dict[str, Any], key: str) -> int:
        """Read an optional non-negative int (default 0 when absent/blank)."""
        if key not in obj or obj[key] in (None, ""):
            return 0
        value = obj[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            Config_Validator._fail(f"'search_preferences.{key}' must be a non-negative integer")
        return value

    @staticmethod
    def _optional_nonneg_int_root(
        obj: dict[str, Any], key: str, *, default: int = 0
    ) -> int:
        if key not in obj or obj[key] is None:
            return default
        value = obj[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            Config_Validator._fail(f"'{key}' must be a non-negative integer")
        return value

    @staticmethod
    def _optional_bool(obj: dict[str, Any], key: str, *, default: bool) -> bool:
        if key not in obj or obj[key] is None:
            return default
        value = obj[key]
        if not isinstance(value, bool):
            Config_Validator._fail(f"'{key}' must be a boolean")
        return value

    @staticmethod
    def _optional_str(obj: dict[str, Any], key: str, *, default: str = "") -> str:
        if key not in obj or obj[key] is None:
            return default
        value = obj[key]
        if not isinstance(value, str):
            Config_Validator._fail(f"'{key}' must be a string")
        return value

    @staticmethod
    def _optional_str_list(
        obj: dict[str, Any], key: str, *, default: list[str]
    ) -> list[str]:
        if key not in obj or obj[key] is None:
            return list(default)
        value = obj[key]
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            Config_Validator._fail(f"'{key}' must be a list of strings")
        return list(value)

    @staticmethod
    def _require_int(
        obj: dict[str, Any], key: str, *, parent: str | None = None
    ) -> int:
        full_key = f"{parent}.{key}" if parent else key
        if key not in obj:
            Config_Validator._fail(f"Missing required config key: '{full_key}'")
        value = obj[key]
        if isinstance(value, bool) or not isinstance(value, int):
            Config_Validator._fail(f"'{full_key}' must be an integer")
        return value

    # ------------------------------------------------------------------
    # Failure helper
    # ------------------------------------------------------------------

    @staticmethod
    def _fail(message: str) -> None:
        """Log the validation error (secrets redacted by the logger) and raise.

        The logger carries a redaction filter, so any Secret value that happened
        to appear in ``message`` is stripped before the line is written
        (Req 3.4, 3.5).
        """
        log.error("Startup validation failed: %s", message)
        raise StartupError(message)

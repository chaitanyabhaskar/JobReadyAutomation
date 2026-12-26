"""Core domain logic: data models, config validation, tracker, engine, email, notifier."""

from jobtool.core.models import (
    HIGH_PRIORITY,
    PHRASE_STATUS_MAP,
    ApplicationRecord,
    ApplyOutcome,
    Config,
    JobListing,
    SearchPrefs,
    Secrets,
    Status,
)
from jobtool.core.config_validator import Config_Validator, StartupError
from jobtool.core.email_processor import (
    Email_Processor,
    HighPriorityEvent,
    ImapConnection,
    ImapFactory,
)
from jobtool.core.notifier import (
    Notifier,
    format_high_priority,
    format_summary,
    format_warning,
)
from jobtool.core.resume_tailor import Resume_Tailor
from jobtool.core.scraper_engine import (
    AlertKind,
    AlertRequest,
    RunResults,
    Scraper_Engine,
    SessionExpired,
)
from jobtool.core.session_manager import NoSessionError, Session_Manager
from jobtool.core.tracker import HEADER as TRACKER_HEADER
from jobtool.core.tracker import Tracker

__all__ = [
    "Status",
    "ApplyOutcome",
    "JobListing",
    "ApplicationRecord",
    "SearchPrefs",
    "Config",
    "Secrets",
    "PHRASE_STATUS_MAP",
    "HIGH_PRIORITY",
    "Session_Manager",
    "NoSessionError",
    "Resume_Tailor",
    "Tracker",
    "TRACKER_HEADER",
    "Config_Validator",
    "StartupError",
    "Email_Processor",
    "HighPriorityEvent",
    "ImapConnection",
    "ImapFactory",
    "Scraper_Engine",
    "SessionExpired",
    "RunResults",
    "AlertRequest",
    "AlertKind",
    "Notifier",
    "format_summary",
    "format_high_priority",
    "format_warning",
]

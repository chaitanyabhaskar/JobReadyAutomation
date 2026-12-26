"""Unit tests for anti-spam company, title, experience, and level guards."""

from __future__ import annotations

from jobtool.core.company_guard import (
    check_role_level_fit,
    company_matches_text,
    extract_experience_bounds,
    is_anonymous_company,
    is_blocked_company,
    normalize_company_name,
    normalize_title,
)


def test_normalize_company_name_variants() -> None:
    assert normalize_company_name("Infosys") == "infosys"
    assert normalize_company_name("Infosys Limited") == "infosys"
    assert normalize_company_name("Infosys Technologies Pvt. Ltd.") == "infosys"
    assert normalize_company_name("IBM India Private Limited") == "ibm"
    assert normalize_company_name("CGI") == "cgi"
    assert normalize_company_name("Adobe Inc.") == "adobe"
    assert normalize_company_name("") == ""


def test_is_anonymous_company() -> None:
    for anon in ("", "Confidential", "CONFIDENTIAL", "Leading Client", "MNC's", "Undisclosed", "Hiring for MNC"):
        assert is_anonymous_company(anon) is True
    for real in ("Infosys", "CGI", "Oracle", "Adobe", "Grid Dynamics"):
        assert is_anonymous_company(real) is False


def test_normalize_title_strips_noise() -> None:
    base = normalize_title("Java Developer")
    assert normalize_title("Java Developer (2-9 y)") == base
    assert normalize_title("Java Developer (3-6 years) Pan India") == base
    assert normalize_title("JAVA Developer-INF (2 - 9) YRS") == base
    assert normalize_title("Java Developer-N") == base


def test_extract_experience_bounds() -> None:
    assert extract_experience_bounds("Senior Dev 5-10 yrs") == (5, 10)
    assert extract_experience_bounds("Backend Engineer 3 to 6 years") == (3, 6)
    assert extract_experience_bounds("6+ years of Java experience") == (6, None)
    assert extract_experience_bounds("WFH Software Developer (110 Vacancies)") == (None, None)
    assert extract_experience_bounds("Founded 10 years ago in India") == (None, None)
    assert extract_experience_bounds("Role requiring 5 years experience") == (5, None)


def test_check_role_level_fit_blocks_mismatched_levels_and_roles() -> None:
    blocked_cases = [
        ("Senior Software Engineer - Java Full Stack, AWS", ""),
        ("Sr. Java Developer", ""),
        ("SSE/Genesys Cloud Contact Center Developer", ""),
        ("Software Engineer III, Full Stack, Google Cloud", ""),
        ("Staff Software Engineer", ""),
        ("Software Engineering Manager", ""),
        ("Sdet Engineer - Oracle", ""),
        ("Production support - Senior Software engineer", ""),
        ("Quality Engineer Specialist - SDET", ""),
        ("Drone Pilot", ""),
        ("Walk-in Drive For Full Stack Developer", ""),
        ("Java Developer", "Required 5 to 9 years of experience"),
        ("Software Engineer", "https://www.naukri.com/job-listings-se-5-to-9-years-123456".replace("-", " ")),
        ("Junior Developer", "0-1 yrs"),
    ]
    for title, desc in blocked_cases:
        ok, reason = check_role_level_fit(
            title, desc, candidate_years=3, max_required_experience_years=4
        )
        assert ok is False, f"expected {title!r} / {desc!r} to be blocked"
        assert reason


def test_check_role_level_fit_allows_target_mid_level_roles() -> None:
    allowed_cases = [
        ("Backend Engineer", "Java Spring Boot microservices, 2-5 yrs"),
        ("Java Developer", "3-6 years experience in Spring Boot"),
        ("Software Engineer - Java API Developer", "2 to 5 years"),
        ("Python Backend Developer", "3+ years experience"),
        ("SRE Engineer", "3-5 years experience"),  # "sr" must NOT match "sre"
    ]
    for title, desc in allowed_cases:
        ok, reason = check_role_level_fit(
            title, desc, candidate_years=3, max_required_experience_years=4
        )
        assert ok is True, f"expected {title!r} to be allowed, got: {reason}"


def test_company_matches_text_uses_word_boundaries() -> None:
    assert company_matches_text("EA", "join our great team and create value") is False
    assert company_matches_text("CGI", "thank you for applying to cgi!") is True
    assert company_matches_text("IBM India", "interview invite from ibm careers") is True
    assert company_matches_text("Confidential", "confidential update") is False


def test_is_blocked_company() -> None:
    blocked = ["Infor", "Infosys", "CGI", "TCS", "Soul AI"]
    assert is_blocked_company("Infor India Pvt. Ltd.", blocked) is True
    assert is_blocked_company("Infosys Limited", blocked) is True
    assert is_blocked_company("CGI", blocked) is True
    assert is_blocked_company("Razorpay", blocked) is False
    assert is_blocked_company("Manhattan Associates", blocked) is False
    assert is_blocked_company("Blue Yonder", blocked) is False

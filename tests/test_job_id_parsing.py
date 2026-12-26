"""Property test for job-ID parsing stability (both adapters).

Feature: job-application-automation, Property 6: Job-ID parsing is stable

*For any* valid job URL, parsing the Unique_Job_ID is deterministic and yields
the same ID when benign tracking query parameters are added, removed, or
reordered.

This exercises the two pure, browser-free parsers:

- :meth:`jobtool.adapters.naukri.NaukriAdapter.parse_job_id`
- :meth:`jobtool.adapters.linkedin.LinkedInAdapter.parse_job_id`

For each adapter a Hypothesis strategy builds a *valid* job URL carrying a known
numeric id, together with an arbitrary, arbitrarily-ordered set of benign
tracking query parameters (``src``, ``utm_*``, ``referer``, ``refId``,
``trackingId``, ``trk`` ...). The test asserts, per generated case:

1. the parsed id equals the id that was planted in the URL,
2. parsing is deterministic (repeated calls agree), and
3. parsing is stable under tracking-param add / remove / reorder (every
   permutation, plus the clean URL with no params, yields the same id).

Both parsers run with no I/O and no browser, so Playwright is never imported.

**Validates: Requirements 4.2**
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from jobtool.adapters.indeed import IndeedAdapter
from jobtool.adapters.linkedin import LinkedInAdapter
from jobtool.adapters.naukri import NaukriAdapter

# ---------------------------------------------------------------------------
# Shared strategies
# ---------------------------------------------------------------------------

# A numeric job id: the trailing all-digit run both adapters key on. Length >= 4
# matches the parsers' ``\d{4,}`` trailing-digit requirement.
_job_id = st.integers(min_value=1000, max_value=10**15 - 1).map(str)

# Hyphen-separated slug words that may precede the id in a slugged URL segment.
# Constrained to lowercase ASCII letters so the slug never itself ends in digits
# (which would otherwise merge into the trailing-digit id).
_slug_word = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz", min_size=1, max_size=8
)
_slug = st.lists(_slug_word, min_size=1, max_size=5).map("-".join)

# Benign tracking parameters that must never affect the parsed id. Keys are drawn
# from a closed set of realistic names; values are arbitrary url-safe tokens.
_tracking_key = st.sampled_from(
    [
        "src",
        "utm_source",
        "utm_medium",
        "utm_campaign",
        "utm_content",
        "utm_term",
        "referer",
        "refId",
        "trackingId",
        "trk",
        "eBP",
        "position",
        "pageNum",
    ]
)
_tracking_value = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=12
)
# A set of (key, value) tracking params with distinct keys so reordering is a
# genuine permutation of the same param set.
_tracking_params = st.dictionaries(
    keys=_tracking_key, values=_tracking_value, min_size=0, max_size=6
).map(lambda d: list(d.items()))


def _with_params(base_url: str, params: list[tuple[str, str]]) -> str:
    """Return ``base_url`` with ``params`` as its query string (order preserved)."""
    parts = urlsplit(base_url)
    query = urlencode(params)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def _rotations(params: list[tuple[str, str]]) -> list[list[tuple[str, str]]]:
    """Yield several orderings of ``params`` (identity, reverse, each rotation)."""
    orderings = [list(params), list(reversed(params))]
    for i in range(len(params)):
        orderings.append(params[i:] + params[:i])
    return orderings


def _assert_stable(parse, clean_url: str, params: list[tuple[str, str]]) -> None:
    """Assert ``parse`` is deterministic and invariant to param add/remove/reorder.

    ``clean_url`` carries no query string. The parsed id from the clean URL is the
    reference; adding ``params`` in any order, and the clean URL itself, must all
    reproduce it, and repeated calls must agree (determinism).
    """
    reference = parse(clean_url)

    # Determinism: repeated calls on the identical input agree.
    assert parse(clean_url) == reference

    # Add + reorder: every ordering of the tracking params yields the same id.
    for ordering in _rotations(params):
        url = _with_params(clean_url, ordering)
        assert parse(url) == reference, (
            f"id changed under tracking params {ordering!r}: "
            f"{parse(url)!r} != {reference!r} ({url!r})"
        )
        # Determinism on the param-bearing URL too.
        assert parse(url) == parse(url)

    # Remove: stripping the query string back to the clean URL is still the id.
    assert parse(clean_url) == reference


# ---------------------------------------------------------------------------
# Naukri
# ---------------------------------------------------------------------------

_naukri = NaukriAdapter()

# Naukri valid-URL shapes carrying a known id:
#   1. slugged final segment ending in the id: /job-listings-<slug>-<id>
#   2. purely-numeric final segment:           /<id>
_naukri_slugged = st.builds(
    lambda slug, jid: (f"https://www.naukri.com/job-listings-{slug}-{jid}", jid),
    _slug,
    _job_id,
)
_naukri_numeric = st.builds(
    lambda jid: (f"https://www.naukri.com/{jid}", jid),
    _job_id,
)
_naukri_url = st.one_of(_naukri_slugged, _naukri_numeric)


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(case=_naukri_url, params=_tracking_params)
def test_naukri_job_id_parsing_is_stable(case, params):
    """Naukri parse_job_id is deterministic and tracking-param invariant.

    Feature: job-application-automation, Property 6: Job-ID parsing is stable
    Validates: Requirements 4.2
    """
    clean_url, expected_id = case

    # The planted id is recovered from the clean URL.
    assert _naukri.parse_job_id(clean_url) == expected_id

    # ... and stays stable under add / remove / reorder of tracking params.
    _assert_stable(_naukri.parse_job_id, clean_url, params)


# ---------------------------------------------------------------------------
# LinkedIn
# ---------------------------------------------------------------------------

_linkedin = LinkedInAdapter()

# LinkedIn valid-URL shapes carrying a known id:
#   1. canonical job-view path:          /jobs/view/<id>/
#   2. slugged job-view path:            /jobs/view/<slug>-<id>/
#   3. collections URL with currentJobId query param
_linkedin_view = st.builds(
    lambda jid: (f"https://www.linkedin.com/jobs/view/{jid}/", jid),
    _job_id,
)
_linkedin_view_slugged = st.builds(
    lambda slug, jid: (
        f"https://www.linkedin.com/jobs/view/{slug}-{jid}/",
        jid,
    ),
    _slug,
    _job_id,
)
_linkedin_collections = st.builds(
    lambda jid: (
        f"https://www.linkedin.com/jobs/collections/recommended/?currentJobId={jid}",
        jid,
    ),
    _job_id,
)
_linkedin_url = st.one_of(
    _linkedin_view, _linkedin_view_slugged, _linkedin_collections
)


def _base_without_query(url: str) -> tuple[str, list[tuple[str, str]]]:
    """Split ``url`` into its path-only base and any pre-existing query params.

    The collections shape carries ``currentJobId`` *in the query string*, which is
    the id itself (not a tracking param). It must be preserved across the stability
    checks, so it is folded into the base params rather than treated as benign.
    """
    parts = urlsplit(url)
    base = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    required = parse_qsl(parts.query)
    return base, required


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(case=_linkedin_url, params=_tracking_params)
def test_linkedin_job_id_parsing_is_stable(case, params):
    """LinkedIn parse_job_id is deterministic and tracking-param invariant.

    Feature: job-application-automation, Property 6: Job-ID parsing is stable
    Validates: Requirements 4.2
    """
    url, expected_id = case

    # The planted id is recovered from the generated URL (query form included).
    assert _linkedin.parse_job_id(url) == expected_id

    base, required = _base_without_query(url)

    if not required:
        # Path-form URL: the clean (query-less) URL is the reference.
        assert _linkedin.parse_job_id(base) == expected_id
        _assert_stable(_linkedin.parse_job_id, base, params)
    else:
        # Query-form URL (currentJobId): the required param must always be present,
        # but benign tracking params may be interleaved in any order around it.
        reference = _linkedin.parse_job_id(url)
        assert reference == expected_id

        for ordering in _rotations(params):
            # currentJobId placed first, then last, to vary its position too.
            combined_front = _with_params(base, required + ordering)
            combined_back = _with_params(base, ordering + required)
            assert _linkedin.parse_job_id(combined_front) == reference
            assert _linkedin.parse_job_id(combined_back) == reference
            # Determinism.
            assert _linkedin.parse_job_id(combined_front) == _linkedin.parse_job_id(
                combined_front
            )


# ---------------------------------------------------------------------------
# Indeed
# ---------------------------------------------------------------------------

_indeed = IndeedAdapter()

# An Indeed job key: a 10-16 char lowercase hex token carried in the ``jk`` query
# param. Build it from hex digits so it matches the parser's expected shape.
_indeed_jk = st.text(alphabet="0123456789abcdef", min_size=10, max_size=16)

# Indeed valid-URL shapes carrying a known job key:
#   1. canonical viewjob query form:  /viewjob?jk=<key>
#   2. result-click redirect form:    /rc/clk?jk=<key>
_indeed_viewjob = st.builds(
    lambda jk: (f"https://in.indeed.com/viewjob?jk={jk}", jk),
    _indeed_jk,
)
_indeed_rcclk = st.builds(
    lambda jk: (f"https://in.indeed.com/rc/clk?jk={jk}", jk),
    _indeed_jk,
)
_indeed_url = st.one_of(_indeed_viewjob, _indeed_rcclk)


@pytest.mark.property
@settings(max_examples=200, deadline=None)
@given(case=_indeed_url, params=_tracking_params)
def test_indeed_job_id_parsing_is_stable(case, params):
    """Indeed parse_job_id is deterministic and tracking-param invariant.

    The ``jk`` job key is the required param (not benign); benign tracking params
    may be interleaved around it in any order and must never change the result.

    Feature: job-application-automation, Property 6: Job-ID parsing is stable
    Validates: Requirements 4.2
    """
    url, expected_jk = case

    # The planted job key is recovered (lowercased) from the generated URL.
    assert _indeed.parse_job_id(url) == expected_jk.lower()

    base, required = _base_without_query(url)
    reference = _indeed.parse_job_id(url)
    assert reference == expected_jk.lower()

    for ordering in _rotations(params):
        combined_front = _with_params(base, required + ordering)
        combined_back = _with_params(base, ordering + required)
        assert _indeed.parse_job_id(combined_front) == reference
        assert _indeed.parse_job_id(combined_back) == reference
        # Determinism.
        assert _indeed.parse_job_id(combined_front) == _indeed.parse_job_id(combined_front)

"""Property test for storage-state persistence round-trip.

Feature: job-application-automation, Property 1: Storage-state persistence round-trip

*For any* exported Playwright storage_state (cookies + localStorage), persisting it
to the state folder and then loading it yields an equivalent storage_state.

Launching a real browser in CI is not viable, so this test exercises the
persistence layer directly. :class:`jobtool.core.session_manager.Session_Manager`
seeds a context from ``<state_dir>/<platform>.json`` via
``browser.new_context(storage_state=str(path))`` and writes it via
``context.storage_state(path=str(path))``. We mirror that contract with fake
Playwright doubles:

- ``_FakeContext.storage_state(path=...)`` writes the provided dict as JSON to
  ``path`` — mirroring how a real Playwright context exports Storage_State in
  :meth:`Session_Manager.manual_login` (Req 1.4).
- ``_FakeBrowser.new_context(storage_state=path)`` reads the JSON at ``path`` and
  exposes it — mirroring how :meth:`Session_Manager.new_context` seeds a fresh
  context from the saved Storage_State (Req 1.2).

The property asserts the round-trip through ``Session_Manager.state_path`` + file
I/O preserves the data: the storage_state read back deep-equals the one written.

**Validates: Requirements 1.4**
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from jobtool.core.session_manager import Session_Manager


# --------------------------------------------------------------------------- #
# Fake Playwright doubles mirroring the Session_Manager <-> Playwright contract
# --------------------------------------------------------------------------- #


class _FakeContext:
    """A stub BrowserContext.

    - When created by ``new_context(storage_state=path)`` it loads and holds the
      JSON Storage_State at ``path`` (what Playwright does to seed a context).
    - ``storage_state(path=...)`` writes the held dict out as JSON, exactly as a
      real Playwright context exports Storage_State on manual-login completion.
    """

    def __init__(self, storage_state: dict[str, Any] | None = None) -> None:
        self._storage_state: dict[str, Any] = storage_state if storage_state is not None else {}

    @property
    def loaded_storage_state(self) -> dict[str, Any]:
        return self._storage_state

    async def storage_state(self, *, path: str) -> dict[str, Any]:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(self._storage_state), encoding="utf-8")
        return self._storage_state

    async def add_init_script(self, script: str) -> None:  # pragma: no cover
        # The real context installs an anti-bot stealth script; a no-op here.
        return None

    async def close(self) -> None:  # pragma: no cover - trivial
        return None


class _FakeBrowser:
    """A stub Browser whose ``new_context(storage_state=path)`` reads path JSON.

    Mirrors Playwright's behaviour where passing ``storage_state=<file>`` seeds
    the new context from the cookies + localStorage persisted in that file.
    """

    async def new_context(self, *, storage_state: str, **_kwargs) -> _FakeContext:
        # Real new_context now also receives user_agent/locale/timezone_id/
        # viewport (anti-bot stealth); the fake accepts and ignores them.
        data = json.loads(Path(storage_state).read_text(encoding="utf-8"))
        return _FakeContext(storage_state=data)


# --------------------------------------------------------------------------- #
# Hypothesis strategies for storage_state-shaped dicts
# --------------------------------------------------------------------------- #

# JSON-safe text: Playwright storage_state is serialized to/from JSON, so we
# constrain generated strings to printable text (no surrogate/control noise that
# would not survive a JSON round-trip meaningfully for this test).
_text = st.text(
    alphabet=st.characters(min_codepoint=32, max_codepoint=0x10FFFF, blacklist_categories=("Cs",)),
    max_size=40,
)


def _cookie() -> st.SearchStrategy[dict[str, Any]]:
    """A Playwright cookie entry (name/value/domain/path plus common fields)."""
    return st.fixed_dictionaries(
        {
            "name": _text,
            "value": _text,
            "domain": st.sampled_from([".naukri.com", ".linkedin.com", "example.com", "localhost"]),
            "path": st.sampled_from(["/", "/jobs", "/account"]),
            "expires": st.floats(min_value=-1, max_value=4_102_444_800, allow_nan=False, allow_infinity=False),
            "httpOnly": st.booleans(),
            "secure": st.booleans(),
            "sameSite": st.sampled_from(["Strict", "Lax", "None"]),
        }
    )


def _local_storage_entry() -> st.SearchStrategy[dict[str, Any]]:
    return st.fixed_dictionaries({"name": _text, "value": _text})


def _origin() -> st.SearchStrategy[dict[str, Any]]:
    """A Playwright origin entry: an origin URL + its localStorage name/value pairs."""
    return st.fixed_dictionaries(
        {
            "origin": st.sampled_from(
                ["https://www.naukri.com", "https://www.linkedin.com", "https://example.com"]
            ),
            "localStorage": st.lists(_local_storage_entry(), max_size=5),
        }
    )


def _storage_state() -> st.SearchStrategy[dict[str, Any]]:
    """A full Playwright storage_state dict: cookies + origins (localStorage)."""
    return st.fixed_dictionaries(
        {
            "cookies": st.lists(_cookie(), max_size=6),
            "origins": st.lists(_origin(), max_size=4),
        }
    )


_PLATFORMS = st.sampled_from(["naukri", "linkedin", "indeed", "whatsapp"])


@pytest.mark.property
@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(storage_state=_storage_state(), platform=_PLATFORMS)
async def test_storage_state_persistence_round_trip(tmp_path_factory, storage_state, platform):
    """Persisting then loading a storage_state yields an equivalent storage_state.

    Feature: job-application-automation, Property 1: Storage-state persistence round-trip
    Validates: Requirements 1.4
    """
    # Isolated temp state_dir per example so examples never collide on disk.
    state_dir = tmp_path_factory.mktemp("state")
    sm = Session_Manager(state_dir=state_dir)

    # --- Persist: export the storage_state exactly as manual_login would ------
    # A context holding the exported state writes it to <state_dir>/<platform>.json
    # via the same state_path helper the Session_Manager uses everywhere.
    exporting_context = _FakeContext(storage_state=storage_state)
    target = sm.state_path(platform)
    await exporting_context.storage_state(path=str(target))

    # The file is written to exactly where the Session_Manager expects to find it.
    assert target == state_dir / f"{platform}.json"
    assert sm.has_session(platform) is True

    # --- Load: seed a fresh context from the persisted state (Req 1.2) --------
    browser = _FakeBrowser()
    loaded_context = await sm.new_context(browser, platform)

    # --- The round-tripped storage_state deep-equals the original. ------------
    assert loaded_context.loaded_storage_state == storage_state

    # And the raw JSON on disk is itself a faithful serialization of the original.
    on_disk = json.loads(target.read_text(encoding="utf-8"))
    assert on_disk == storage_state

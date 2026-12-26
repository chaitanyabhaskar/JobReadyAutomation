"""Shared pytest configuration.

Ensures ``src/`` is importable so the test suite collects and runs even without an
editable install of the package.
"""

from __future__ import annotations

import sys
from pathlib import Path

_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

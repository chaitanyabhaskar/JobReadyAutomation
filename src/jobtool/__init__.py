"""jobtool - self-hosted, Windows-based automated job application and tracking tool.

Each invocation is a single short-lived process (a Run). All cross-Run state lives
on disk under the application root (see :mod:`jobtool.io.layout`).
"""

__version__ = "0.1.0"

__all__ = ["__version__"]

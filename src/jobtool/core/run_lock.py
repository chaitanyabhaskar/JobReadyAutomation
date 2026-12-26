"""Run Lock: single-Run concurrency guard (Requirement 8.3).

Only one Run may execute at a time. The lock is a file in the ``state/`` folder
(``state/run.lock``) created with exclusive-create semantics so that two
overlapping invocations cannot both believe they hold it:

- :meth:`RunLock.acquire` atomically creates ``run.lock`` with
  ``os.open(..., O_CREAT | O_EXCL)``. On success it writes the current PID and an
  ISO-8601 start timestamp and returns ``True``.
- If the file already exists and names a *live* PID, the lock is held by another
  Run and :meth:`acquire` returns ``False`` without touching it.
- If the file exists but its PID is no longer alive (a Run crashed or the machine
  was reset mid-run), the lock is *stale*: it is removed and re-created, and
  :meth:`acquire` returns ``True``.
- :meth:`release` removes the lock file. It is idempotent and safe to call even
  if the lock was never acquired by this process.

Process-liveness detection is cross-platform. On POSIX a ``kill(pid, 0)`` probe
is authoritative. On Windows there is no signal-0 convention, so liveness is
checked by opening the process via the Win32 ``OpenProcess`` API through
``ctypes``; a ``tasklist`` fallback covers the unlikely case where that fails.
"""

from __future__ import annotations

import datetime as _dt
import errno
import logging
import os
import sys
from pathlib import Path

from jobtool.io.layout import Layout, build_layout

log = logging.getLogger("jobtool")

#: Separator between the PID line and the start-time line inside ``run.lock``.
#: The file format is intentionally trivial: two lines, ``<pid>\n<iso-time>\n``.


class RunLock:
    """Exclusive single-Run lock backed by ``state/run.lock``.

    Parameters
    ----------
    layout:
        Optional resolved :class:`~jobtool.io.layout.Layout`. When omitted, the
        layout is resolved from the standard precedence (explicit arg >
        ``JOBTOOL_APP_ROOT`` > cwd) via :func:`build_layout`.
    lock_path:
        Optional explicit path to the lock file, overriding ``layout.run_lock``.
        Mainly useful for tests that want an isolated file.
    """

    def __init__(
        self,
        layout: Layout | None = None,
        *,
        lock_path: str | os.PathLike[str] | None = None,
    ) -> None:
        self._layout = layout if layout is not None else build_layout()
        self._path: Path = Path(lock_path) if lock_path is not None else self._layout.run_lock
        # Whether *this* instance currently believes it holds the lock.
        self._held = False

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    @property
    def path(self) -> Path:
        """Absolute path to the lock file (``state/run.lock``)."""
        return self._path

    def acquire(self) -> bool:
        """Attempt to acquire the Run Lock.

        Returns ``True`` when this process now holds the lock (either a fresh
        acquisition or after reclaiming a stale lock), and ``False`` when the
        lock is held by another live Run.
        """
        # Ensure the state/ directory exists before we try to create the file.
        self._path.parent.mkdir(parents=True, exist_ok=True)

        if self._try_create():
            self._held = True
            return True

        # The file already exists. Decide whether it is live or stale.
        holder_pid = self._read_holder_pid()
        if holder_pid is not None and _pid_is_alive(holder_pid):
            log.info("Run Lock held by live PID %s; not acquiring", holder_pid)
            return False

        # Stale (or unreadable) lock: reclaim it. Reclaiming is best-effort and
        # race-safe because the final create is still O_EXCL -- if another Run
        # wins the race between our unlink and create, our create fails and we
        # report the lock as held.
        log.warning(
            "Run Lock at %s is stale (holder PID %s not alive); reclaiming",
            self._path,
            holder_pid,
        )
        try:
            self._path.unlink()
        except FileNotFoundError:
            # Someone else already removed it; fall through to the create below.
            pass
        except OSError as exc:  # pragma: no cover - unexpected filesystem error
            log.error("Failed to remove stale Run Lock %s: %s", self._path, exc)
            return False

        if self._try_create():
            self._held = True
            return True

        # Lost the reclaim race: another Run created the lock first.
        log.info("Lost race reclaiming stale Run Lock; another Run holds it now")
        return False

    def release(self) -> None:
        """Remove the lock file. Idempotent and never raises for a missing file."""
        try:
            self._path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:  # pragma: no cover - unexpected filesystem error
            log.error("Failed to release Run Lock %s: %s", self._path, exc)
        finally:
            self._held = False

    def is_held(self) -> bool:
        """Return whether this instance currently believes it holds the lock."""
        return self._held

    # Context-manager sugar so callers can ``with RunLock(...) as acquired:``.
    def __enter__(self) -> "RunLock":
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._held:
            self.release()

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #

    def _try_create(self) -> bool:
        """Atomically create the lock file and write PID + start time.

        Returns ``True`` on success, ``False`` if the file already exists
        (``EEXIST``). Any other OSError propagates.
        """
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(self._path, flags, 0o644)
        except FileExistsError:
            return False
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                return False
            raise

        try:
            payload = f"{os.getpid()}\n{_dt.datetime.now().astimezone().isoformat()}\n"
            os.write(fd, payload.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        return True

    def _read_holder_pid(self) -> int | None:
        """Read and parse the PID recorded in the lock file.

        Returns the PID as an int, or ``None`` if the file is missing, empty, or
        its first line is not a valid integer.
        """
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError:  # pragma: no cover - unexpected filesystem error
            return None

        first_line = text.strip().splitlines()[0] if text.strip() else ""
        try:
            return int(first_line)
        except ValueError:
            return None


def _pid_is_alive(pid: int) -> bool:
    """Return whether a process with ``pid`` is currently running.

    Cross-platform:
      * POSIX uses ``os.kill(pid, 0)`` -- no signal is sent; it only probes
        existence and permission.
      * Windows has no signal-0 convention, so liveness is probed via the Win32
        ``OpenProcess`` API through ``ctypes``, with a ``tasklist`` fallback.

    Non-positive PIDs are treated as not alive (process-group / "any process"
    semantics are never what a lock holder means).
    """
    if pid <= 0:
        return False

    if sys.platform == "win32":
        return _pid_is_alive_windows(pid)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # The process exists but we lack permission to signal it -> it is alive.
        return True
    except OSError:  # pragma: no cover - defensive
        return False
    return True


def _pid_is_alive_windows(pid: int) -> bool:
    """Windows-specific liveness check.

    Primary path: ``OpenProcess`` with ``PROCESS_QUERY_LIMITED_INFORMATION``.
    A valid handle means the process exists; ``ERROR_INVALID_PARAMETER`` (87)
    means there is no such process; ``ERROR_ACCESS_DENIED`` (5) means the process
    exists but is not queryable by us (still alive). If the ``ctypes`` probe
    raises for any reason, fall back to parsing ``tasklist`` output.
    """
    try:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        ERROR_ACCESS_DENIED = 5
        ERROR_INVALID_PARAMETER = 87

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)

        handle = kernel32.OpenProcess(
            PROCESS_QUERY_LIMITED_INFORMATION, False, wintypes.DWORD(pid)
        )
        if handle:
            kernel32.CloseHandle(handle)
            return True

        err = ctypes.get_last_error()
        if err == ERROR_ACCESS_DENIED:
            # Exists but not queryable by us -> treat as alive.
            return True
        if err == ERROR_INVALID_PARAMETER:
            return False
        # Any other error: fall through to the tasklist fallback.
    except Exception:  # pragma: no cover - ctypes unavailable or failed
        pass

    return _pid_is_alive_tasklist(pid)


def _pid_is_alive_tasklist(pid: int) -> bool:
    """Fallback Windows liveness check that parses ``tasklist`` output."""
    import subprocess

    try:
        completed = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):  # pragma: no cover - tasklist missing
        # If we cannot determine liveness, err on the side of "alive" so we never
        # wrongly steal a lock from a running Run.
        return True

    output = completed.stdout or ""
    # tasklist prints a localized "no tasks" banner on stdout when nothing
    # matches; a real match contains the PID as a quoted CSV field.
    return f'"{pid}"' in output

"""
Where the suites keep their scratch files.

Each suite gets one folder under the system's temp folder - %TEMP% on Windows,
/tmp on Linux and macOS - and the folder is removed when the suite exits,
whether it passed, failed or crashed. Not a suite itself: the leading
underscore without "selftest" keeps it out of the run-everything loop.
"""
import atexit
import os
import shutil
import stat
import sys
import tempfile
from pathlib import Path

# Output sent to a file on Windows is in an old encoding that lacks most of
# Unicode. Write what it lacks as an escape rather than stopping there.
for _stream in (sys.stdout, sys.stderr):
    _stream.reconfigure(errors="backslashreplace")

# Resolved, because Photo Scout resolves every path it is given. GitHub's Windows
# machines name the temp folder in the old short form (C:\Users\RUNNER~1\...),
# which would otherwise never match the full paths the scripts record.
TEST_ROOT = Path(tempfile.gettempdir()).resolve() / "photo-scout-tests"


def _remove(path: Path) -> None:
    # Windows refuses to delete a read-only file, and some suites make files
    # read-only on purpose. Clear the flag and try again.
    def retry(func, p, _exc):
        try:
            os.chmod(p, stat.S_IWRITE)
            func(p)
        except OSError:
            pass
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=retry)
    else:
        shutil.rmtree(path, onerror=retry)
    try:
        TEST_ROOT.rmdir()          # only succeeds once no suite is using it
    except OSError:
        pass


def scratch(name: str) -> Path:
    """An empty folder for one suite, deleted again when the suite exits."""
    path = TEST_ROOT / name
    if path.exists():
        _remove(path)               # left over from a run that was killed
    path.mkdir(parents=True)
    atexit.register(lambda: path.exists() and _remove(path))
    return path

"""
What a suite does when something it needs is not installed.

It says what is missing and how to get it, and the checks that need it are
skipped rather than failed: most contributors have no reason to install Node to
fix a typo. GitHub has everything installed, and sets PHOTO_SCOUT_TESTS_STRICT
so that there a missing tool is a failure and cannot go unnoticed.
"""
import importlib.util
import os
import shutil
import sys

HOW = {
    "boto3": "pip install -r requirements-s3.txt",
    "ffmpeg": "winget install Gyan.FFmpeg, brew install ffmpeg, or apt install ffmpeg",
    "flask": "pip install -r hearts/requirements.txt",
    "node": "winget install OpenJS.NodeJS.LTS, or see nodejs.org",
    "pillow_heif": "pip install -r requirements.txt",
    "playwright": "pip install playwright, then python -m playwright install chromium",
    "torch": "see INSTALL.md",
    "transformers": "pip install -r requirements.txt",
}
COMMANDS = ("ffmpeg", "node")
STRICT = bool(os.environ.get("PHOTO_SCOUT_TESTS_STRICT"))


def _missing(name: str) -> None:
    print(f"{'FAIL' if STRICT else 'SKIP'}  {name} is not installed ({HOW[name]})")
    if STRICT:
        sys.exit(1)


def have(name: str) -> bool:
    """Whether a package or command is installed, saying so if it is not."""
    found = (shutil.which(name) if name in COMMANDS
             else importlib.util.find_spec(name))
    if not found:
        _missing(name)
    return bool(found)


def need(*names: str, ok: bool = True) -> None:
    """End the suite here if something is missing. `ok` is how it has gone so far."""
    if not all([have(n) for n in names]):
        finish_early(ok)


def finish_early(ok: bool) -> None:
    print("\n" + ("THE REST WAS SKIPPED" if ok else "SOME CHECKS FAILED"))
    sys.exit(0 if ok else 1)


def find_browser():
    """Playwright's sync_playwright if its Chromium starts, else None."""
    if not have("playwright"):
        return None
    from playwright.sync_api import Error, sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch().close()
    except Error as exc:
        if "playwright install" not in str(exc):
            raise
        _missing("playwright")       # the package is there, its browser is not
        return None
    return sync_playwright


def browser(ok: bool = True):
    """The same, ending the suite here if there is none."""
    return find_browser() or finish_early(ok)

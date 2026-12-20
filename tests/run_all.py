"""
Run every suite and say how it went.

    python tests/run_all.py                 all of them
    python tests/run_all.py tags ghost      only those

Each suite's full output goes in test-logs/. The exit code is 1 if any failed.
"""
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOGS = HERE.parent / "test-logs"
TIMEOUT = 900                   # seconds; a suite stuck this long has failed


def run(suite: Path) -> tuple[str, int, str]:
    # An ended pipe for a keyboard, so nothing can wait for an answer. UTF-8
    # both ways: a console's own encoding cannot print every check.
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
    # The tests use made-up keys, never ones left set in the terminal.
    for name in ("GHOST_ADMIN_KEY", "HEARTS_ADMIN_TOKEN"):
        env.pop(name, None)
    try:
        r = subprocess.run([sys.executable, str(suite)], input=b"", env=env, timeout=TIMEOUT,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out, code = r.stdout, r.returncode
    except subprocess.TimeoutExpired as exc:
        out, code = (exc.stdout or b"") + f"\nFAIL  stopped after {TIMEOUT} s\n".encode(), 1
    text = out.decode("utf-8", "replace").replace("\r\n", "\n")
    (LOGS / f"{suite.stem}.log").write_text(text, encoding="utf-8")
    return text, code, "\n".join(re.findall(r"^SKIP  (.*)", text, re.M))


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    wanted = {n.removeprefix("_selftest").removesuffix(".py").strip("_") for n in sys.argv[1:]}
    suites = [p for p in sorted(HERE.glob("_selftest*.py"))
              if not wanted or p.stem.removeprefix("_selftest").strip("_") in wanted]
    if not suites:
        print("No suite by that name.")
        return 2
    LOGS.mkdir(exist_ok=True)
    on_github = bool(os.environ.get("GITHUB_ACTIONS"))
    failed, skips, checks, started = [], [], 0, time.time()
    for suite in suites:
        t = time.time()
        text, code, skipped = run(suite)
        passed = len(re.findall(r"^PASS", text, re.M))
        checks += passed
        word = "FAILED" if code else ("passed" if passed else "skipped")
        print(f"{word:8s}{suite.stem:30s}{passed:4d} checks {time.time() - t:5.0f} s", flush=True)
        for line in skipped.splitlines():
            skips.append(line)
            print(f"          not run: {line}")
        if code:
            failed.append(suite.stem)
            lines = re.findall(r"^FAIL.*", text, re.M) or text.strip().splitlines()[-3:]
            for line in lines[:10]:
                print(f"          {line[:200]}")
        if on_github:
            print(f"::group::{suite.stem} in full\n{text}\n::endgroup::", flush=True)

    print(f"\n{len(suites) - len(failed)} of {len(suites)} suites without a failure, "
          f"{checks} checks passed, in {time.time() - started:.0f} s")
    if skips:
        print(f"{len(skips)} part(s) not run; the reasons are above")
    if failed:
        print(f"FAILED: {', '.join(failed)}   (full output in {LOGS})")
        if on_github:
            print(f"::error::Suites that failed: {', '.join(failed)}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())

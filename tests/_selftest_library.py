"""
One output folder, one library.

Checked here: that --root is needed only the first time; that a second library is
never added to an output folder, by either script, and nothing is changed or
deleted when it is refused; that reports and calibration work with the drive
away, while scoring, --reset and publishing do not; and that switching libraries
takes --reset.
"""
import contextlib
import io
import shutil
import sqlite3

from _shared import Bench, check, finish, scorer  # noqa: E402
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("library")
import photo_scout as ps                          # noqa: E402

bench = Bench(SCRATCH / "one", ["2019 Trip"] * 2 + ["2020 Trip"], scorer(6.0, 5.0), all_top=True)
other = Bench(SCRATCH / "two", ["2019 Trip"] * 2, scorer(6.0, 5.0), all_top=True, seed=5)
LIB, OUT, OTHER = bench.lib, bench.out, other.lib


def scout(*a, out=OUT, bench=bench):
    """photo_scout.py with just these options: exit code and log."""
    buf = io.StringIO()
    with bench._in_place(), contextlib.redirect_stdout(buf):
        rc = ps.main(["--out", str(out), "--no-video", *a])
    return rc, buf.getvalue()


def everything(folder=OUT):
    """What is in an output folder, less the logs."""
    return {str(p.relative_to(folder)): p.read_bytes() for p in folder.rglob("*")
            if p.is_file() and ps.LOG_DIR not in p.parts}


print("=== --root is needed once ===")
rc, log = scout()
check("a new output folder asks for it", rc == 2 and "--root is needed" in log and not OUT.exists(), log)
rc, log = scout("--report-only")
check("whatever the run", rc == 2 and "--root is needed" in log)
rc, log = scout("--root", str(LIB), "--folder", "2019 Trip")
check("given, it is used", rc == 0 and len(bench.table()) == 2, log[-300:])
rc, log = scout()
check("after that a run without it looks through the same library", rc == 0
      and f"Library (read-only): {LIB}" in log and len(bench.table()) == 3, log[:600])
for flag in ("--report-only", "--calibrate", "--rescore"):
    rc, log = scout(flag)
    check(f"so does {flag}", rc == 0 and str(LIB) in log and len(bench.table()) == 3, log[-300:])
rc, log = scout("--rescore", "--folder", "2020 Trip")
check("and --folder is found inside it", rc == 0 and "Found 1 images" in log, log[:600])
rc, log = scout("--root", str(LIB))
check("giving the same one again is fine", rc == 0)
rc, log = scout("--root", str(LIB / ".." / "lib"), "--report-only")
check("however it is written", rc == 0)

print("\n=== another library ===")
before = everything()
for a in ((), ("--report-only",), ("--calibrate",), ("--rescore",), ("--folder", "2019 Trip")):
    rc, log = scout("--root", str(OTHER), *a)
    check(f"refused{' with ' + a[0] if a else ''}, changing nothing", rc == 2 and everything() == before
          and "already holds the scores" in log, log)
check("it names both, and the ways on", str(LIB) in log and str(OTHER) in log
      and all(w in log for w in ("--folder", "--out", "--reset. This erases its scores")), log)
rc, log = scout("--root", str(LIB / "2019 Trip"))
check("a folder inside the library: refused, with the option to use", rc == 2
      and '--folder "2019 Trip"' in log and everything() == before, log)
rc, log = scout("--root", str(LIB.parent / "typo"))
check("a folder that is not there: says so, and which library this is", rc == 2
      and "root not found" in log and str(LIB) in log and "--reset" not in log, log)
rc, log = scout("--root", str(LIB.parent / "typo"), "--reset", "--yes")
check("and --reset does not erase anything for it", rc == 2 and everything() == before)
rc, log = scout("--root", str(OTHER), out=SCRATCH / "out2", bench=other)
check("it can have an output folder of its own", rc == 0 and everything() == before)

print("\n=== with the drive away ===")
AWAY = SCRATCH / "unplugged"
LIB.rename(AWAY)
for flag in ("--report-only", "--calibrate"):
    rc, log = scout(flag)
    check(f"{flag} still works, with a note", rc == 0 and "is not reachable" in log
          and len(bench.table()) == 3, log[-600:])
    rc, log = scout("--root", str(LIB), flag)
    check("and with --root given", rc == 0 and "is not reachable" in log)
before = everything()
for a in ((), ("--rescore",), ("--reset", "--yes"), ("--reset", "--yes", "--report-only")):
    rc, log = scout(*a)
    check(f"{a[0] if a else 'scoring'} stops, and erases nothing", rc == 2 and "root not found" in log
          and "Is the drive connected?" in log and everything() == before, log)
rc, log, page = bench.publish()
check("publishing stops", rc == 2 and page is None and "can't be reached" in log)
AWAY.rename(LIB)

print("\n=== an output folder that has two ===")
real, ps.libraries_in = ps.libraries_in, lambda out: []       # as it could happen before
scout("--root", str(OTHER))
ps.libraries_in = real
check("(both are in it)", len(ps.libraries_in(OUT)) == 2)
before = everything()
for a in ((), ("--report-only",), ("--root", str(LIB)), ("--reset", "--yes")):
    rc, log = scout(*a)
    check(f"{' '.join(a[:1]) or 'a plain run'} stops, naming both", rc == 2 and "more than one library" in log
          and str(LIB) in log and str(OTHER) in log and everything() == before, log)
for a in ((), ("--dry-run",), ("--yes",)):
    rc, log, page = bench.publish(*a)
    check(f"nothing is published{' with ' + a[0] if a else ''}", rc == 2 and page is None
          and "more than one library" in log and "Nothing was published" in log, log[-400:])

print("\n=== switching with --reset ===")
rc, log = scout("--root", str(LIB), "--reset", "--yes")
check("--root and --reset start it again with one", rc == 0 and ps.libraries_in(OUT) == [LIB]
      and len(bench.table()) == 3, log[-300:])
rc, log, page = bench.publish()
check("which can be published", rc == 0 and page, log[-300:])
rc, log = scout("--reset", "--yes")
check("--reset alone keeps the library it had", rc == 0 and ps.libraries_in(OUT) == [LIB])
rc, log = scout("--root", str(OTHER), "--reset", "--yes")
check("and with another --root, changes to that", rc == 0 and ps.libraries_in(OUT) == [OTHER])

print("\n=== scores from an older version ===")
scout("--root", str(LIB), "--reset", "--yes")
(OUT / "tags.json").write_text("{}", encoding="utf-8")
with contextlib.closing(sqlite3.connect(OUT / "scores.sqlite3")) as conn:
    kept = [r[1] for r in conn.execute("PRAGMA table_info(photos)") if not r[1].startswith("edge_")]
    conn.executescript(f"CREATE TABLE old AS SELECT {', '.join(kept)} FROM photos; "
                       "DROP TABLE photos; ALTER TABLE old RENAME TO photos;")
before = everything()
for a in ((), ("--report-only",), ("--rescore",), ("--root", str(LIB))):
    rc, log = scout(*a)
    check(f"{a[0] if a else 'a plain run'} says so, and how to go on", rc == 2 and "older version of Photo Scout" in log
          and "--reset" in log and everything() == before, log)
rc, log, page = bench.publish()
check("so does publishing", rc == 2 and page is None and "older version" in log
      and "Nothing was published" in log, log[-400:])
rc, log = scout("--reset", "--yes")
check("--reset puts it right and keeps tags.json", rc == 0 and len(bench.table()) == 3
      and (OUT / "tags.json").exists(), log[-300:])
rc, log, page = bench.publish()
check("and it can be published", rc == 0 and page, log[-300:])

print("\n=== reading the library from a row ===")
for path, rel, want in ((r"D:\Photos\Trip\a.NEF", r"Trip\a.NEF", "D:\\Photos\\"), (r"D:\a.jpg", "a.jpg", "D:\\"),
                        ("/lib/Trip/a.jpg", "Trip/a.jpg", "/lib/"), ("/lib/xa.jpg", "a.jpg", None),
                        ("/lib/a.jpg", "", None), ("/lib/clip.mp4" + ps.VIRTUAL_SEP + "3.000",
                                                  "clip.mp4" + ps.VIRTUAL_SEP + "3.000", "/lib/")):
    got = ps.library_root({"path": path, "rel_path": rel})
    check(f"{path} less {rel or 'nothing'}", got == want, str(got))

shutil.rmtree(SCRATCH, ignore_errors=True)
finish()

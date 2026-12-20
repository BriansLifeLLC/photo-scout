"""
Proves the photo library is read-only.

Takes a byte-level fingerprint of every file under the library (name, size,
mtime, content hash) plus the full directory tree, runs the complete pipeline,
and asserts the fingerprint is bit-identical afterwards. Also checks that output
defaults outside the library and that pointing it inside is refused.
"""
import hashlib, io, contextlib, shutil, subprocess, sys
from pathlib import Path
import numpy as np
from PIL import Image

# The suites live in tests/ but import the scripts from the repository root,
# so ROOT - not this file's own folder - is what goes on sys.path.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import _tools                                     # noqa: E402
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("readonly")
_tools.need("ffmpeg")
import photo_scout as ps

LIB = SCRATCH / "ro_library"
WORK = SCRATCH / "ro_workdir"
for d in (LIB, WORK):
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)

rng = np.random.default_rng(21)
# >= 30 keepers so --calibrate has enough to work with
for folder, n in {"2011 Wyoming": 18, "2011 Wyoming/Old Faithful": 8, "2010 Arches": 12}.items():
    d = LIB / folder
    d.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        Image.fromarray(rng.integers(0, 255, (10, 15, 3), dtype=np.uint8)) \
             .resize((1400, 950), Image.BICUBIC) \
             .save(d / f"DSC_{i:04d}.JPG", "JPEG", quality=90)
# a clip too, so the video path is exercised against the read-only library
subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi",
                "-i", "testsrc2=s=960x540:r=25:d=8", "-c:v", "libx264",
                "-pix_fmt", "yuv420p", str(LIB / "2011 Wyoming" / "CLIP.MP4")], check=True)
# sidecars and oddities that must also survive untouched
(LIB / "2011 Wyoming" / "DSC_0000.xmp").write_text("<x>sidecar</x>")
(LIB / "sync.ffs_db").write_bytes(b"\x00\x01sync state")

def fingerprint(base: Path) -> dict:
    out = {}
    for p in sorted(base.rglob("*")):
        rel = str(p.relative_to(base))
        if p.is_dir():
            out[rel + "/"] = ("dir", None, None)
        else:
            st = p.stat()
            out[rel] = (st.st_size, int(st.st_mtime),
                        hashlib.sha256(p.read_bytes()).hexdigest())
    return out

before = fingerprint(LIB)
print(f"library fingerprint: {len(before)} entries")

class FakeScorer:
    def __init__(self, *a, **k): pass
    def score(self, img, detail=None):
        # high enough that surviving video frames clear VIDEO_EXTRACT_MIN_SCORE,
        # so the extraction path writes into the work dir during this run
        self.n = getattr(self, "n", 0) + 1
        return {"laion_raw": 6.9 - (self.n % 7) * 0.05, "musiq_raw": 6.0,
                "subject_score": 99.0,
                "subject_label": ps.PRIMARY_PROMPTS[0][1], "subject_tier": "primary"}
ps.Scorer = FakeScorer

ok = True
def check(label, cond, extra=""):
    global ok
    ok &= bool(cond)
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  {extra}" if extra else ""))

OUT = WORK / "_photo_scout"

print("\n=== a full pipeline run against the library ===")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    ps.main(["--root", str(LIB), "--out", str(OUT)])
    ps.main(["--root", str(LIB), "--out", str(OUT), "--calibrate"])
    ps.main(["--root", str(LIB), "--out", str(OUT), "--report-only"])
    ps.main(["--root", str(LIB), "--out", str(OUT), "--rescore"])
log = buf.getvalue()
check("pipeline ran", (OUT / "report.html").exists())
check("log states the library is read-only", "Library (read-only)" in log)

after = fingerprint(LIB)
added = sorted(set(after) - set(before))
removed = sorted(set(before) - set(after))
changed = sorted(k for k in before.keys() & after.keys() if before[k] != after[k])

print("\n=== the library must be byte-identical ===")
check("nothing added to the library", not added, str(added[:5]))
check("nothing removed from the library", not removed, str(removed[:5]))
check("no file contents or mtimes changed", not changed, str(changed[:5]))
check("entry count unchanged", len(before) == len(after), f"{len(before)} -> {len(after)}")
check("no _photo_scout inside the library", not (LIB / "_photo_scout").exists())
check("no stray files at the library root",
      sorted(p.name for p in LIB.iterdir()) ==
      ["2010 Arches", "2011 Wyoming", "sync.ffs_db"],
      str(sorted(p.name for p in LIB.iterdir())))

print("\n=== everything landed in the work directory instead ===")
for want in ("scores.sqlite3", "report.html", "report.csv", "thumbs",
             "previews", "calibration.json"):
    check(f"output has {want}", (OUT / want).exists())
check("extracted stills go there too", (OUT / "extracted_stills").exists())

print("\n=== a changed setting takes effect on the next run of any kind ===")
import sqlite3


def grades():
    con = sqlite3.connect(OUT / "scores.sqlite3")
    got = dict(con.execute("SELECT verdict, COUNT(*) FROM photos GROUP BY verdict").fetchall())
    notes = [n for (n,) in con.execute("SELECT note FROM photos")]
    con.close()
    return got, notes


def report_only():
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        ps.main(["--root", str(LIB), "--out", str(OUT), "--report-only"])
    return buf.getvalue()


tops = grades()[0].get("TOP PICK", 0)
check("the calibrated library has TOP PICKs to begin with", tops > 0, grades()[0])
_saved = ps.TOP_PICK_MIN_AESTHETIC_LAION, ps.TOP_PICK_MIN_AESTHETIC_MUSIQ
ps.TOP_PICK_MIN_AESTHETIC_LAION = ps.TOP_PICK_MIN_AESTHETIC_MUSIQ = 99.0
log2 = report_only()
check("a raised floor applies on a --report-only run", "TOP PICK" not in grades()[0], grades()[0])
check("with nothing rescored", "no models loaded - reports only" in log2)
ps.TOP_PICK_MIN_AESTHETIC_LAION, ps.TOP_PICK_MIN_AESTHETIC_MUSIQ = _saved
report_only()
check("putting it back restores the verdicts", grades()[0].get("TOP PICK", 0) == tops, grades()[0])

con = sqlite3.connect(OUT / "scores.sqlite3")
con.execute("UPDATE photos SET note = 'stale text from an older version'")
con.commit()
con.close()
report_only()
check("card text left by an older version is replaced by the next run",
      not any(n == "stale text from an older version" for n in grades()[1]))

_bands, _cal = ps.SHIPPED["VERDICT_BANDS"], OUT / "calibration.json"
_cal.rename(OUT / "calibration.saved")
try:
    ps.SHIPPED["VERDICT_BANDS"] = [(0.0, "TOP PICK"), (-1.0, "STRONG"), (-2.0, "MAYBE"), (-3.0, "PASS")]
    report_only()
    check("uncalibrated, VERDICT_BANDS in the script apply on the next run too",
          set(grades()[0]) == {"TOP PICK"}, grades()[0])
finally:
    ps.SHIPPED["VERDICT_BANDS"] = _bands
    (OUT / "calibration.saved").rename(_cal)
report_only()
check("and the saved curve applies again once it is back", grades()[0].get("TOP PICK", 0) == tops,
      grades()[0])
check("the library is still untouched", fingerprint(LIB) == before)

print("\n=== pointing --out inside the library is refused ===")
for bad in (LIB, LIB / "_photo_scout", LIB / "2011 Wyoming" / "out"):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = ps.main(["--root", str(LIB), "--out", str(bad)])
    check(f"refused --out {bad.name!r}", rc == 2 and "read-only" in buf.getvalue(),
          f"rc={rc}")
check("refusal created nothing", not (LIB / "_photo_scout").exists())

print("\n=== --reset cannot touch the library ===")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    refused = ps.run_reset(LIB, LIB / "_photo_scout", True)
check("reset refuses a target inside the library", refused is False)
# and it must refuse a directory that isn't ours, whatever it's called
FOREIGN = SCRATCH / "ro_foreign"; shutil.rmtree(FOREIGN, ignore_errors=True)
FOREIGN.mkdir(); (FOREIGN / "someones_taxes.pdf").write_text("important")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    refused = ps.run_reset(LIB, FOREIGN, True)
check("reset refuses a directory with no scores.sqlite3",
      refused is False and (FOREIGN / "someones_taxes.pdf").exists(),
      buf.getvalue().strip().splitlines()[0][11:60] if buf.getvalue() else "")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    refused = ps.run_reset(LIB, LIB, True)
check("reset refuses the library root", refused is False and LIB.exists())
check("library still intact after reset attempts", fingerprint(LIB) == before)

print("\n=== nor can the library sit inside the output folder ===")
NEST = SCRATCH / "ro_nest"; shutil.rmtree(NEST, ignore_errors=True)
(NEST / "Photos").mkdir(parents=True); (NEST / "other").mkdir()
for p in (NEST / "Photos" / "keep.jpg", NEST / "other" / "family.jpg", NEST / "notes.txt"):
    p.write_bytes(b"irreplaceable")
def survives():
    return all(p.read_bytes() == b"irreplaceable" for p in
               (NEST / "Photos" / "keep.jpg", NEST / "other" / "family.jpg", NEST / "notes.txt"))
for extra in ([], ["--reset", "--yes"]):
    with contextlib.redirect_stdout(io.StringIO()):
        rc = ps.main(["--root", str(NEST / "Photos"), "--out", str(NEST), "--report-only"] + extra)
    check(f"refused {extra}", rc == 2 and not (NEST / "scores.sqlite3").exists() and survives())
# An earlier version accepted that layout, so its database may already be there.
ps.Cache(NEST / "scores.sqlite3").close()
with contextlib.redirect_stdout(io.StringIO()):
    refused = ps.run_reset(NEST / "Photos", NEST, True)
check("reset refuses a folder that holds the library", refused is False and survives())

print("\n=== --reset removes only what Photo Scout made ===")
for d in ("thumbs", "previews", "logs"):
    (NEST / d).mkdir(); (NEST / d / "x.jpg").write_bytes(b"x")
(NEST / "report.csv").write_text("x")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    done = ps.run_reset(LIB, NEST, True)
check("its own files are gone", done and not any(
    (NEST / n).exists() for n in ("thumbs", "previews", "logs", "report.csv", "scores.sqlite3")))
check("everything else is still there, and it said so", survives()
      and "Left alone" in buf.getvalue() and "notes.txt" in buf.getvalue(), buf.getvalue()[-400:])

print("\n=== default output location ===")
check("default is beside the script, not in the library",
      ps.DEFAULT_OUT_DIR.parent == Path(ps.__file__).resolve().parent,
      str(ps.DEFAULT_OUT_DIR))

print("\n" + ("ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED"))
sys.exit(0 if ok else 1)

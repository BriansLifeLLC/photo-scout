"""
hide_from_photo_scout: folders whose contents never reach a report.

Two halves have to work, and the second is the one people actually need:

  1. The walker prunes the folder, so nothing inside is ever opened or scored.
  2. The report filters on the path, so dropping the folder into a library that
     has ALREADY been scored hides those photographs immediately, with no
     rescore - and renaming it back brings them straight back.
"""
import contextlib, io, shutil, sqlite3, sys
from pathlib import Path
import numpy as np
from PIL import Image

# The suites live in tests/ but import the scripts from the repository root,
# so ROOT - not this file's own folder - is what goes on sys.path.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("hidden")
import photo_scout as ps                      # noqa: E402
import photo_scout_ghost as pg                # noqa: E402

ok = True
def check(label, cond, extra=""):
    global ok
    ok &= bool(cond)
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  {extra}" if extra else ""))


print("=== recognizing a hidden path ===")
H = ps.HIDE_DIR_NAME
for path, want in (
        (f"{H}/DSC_0001.NEF", True),
        (f"2011 Wyoming/{H}/DSC_0001.NEF", True),
        (f"2011 Wyoming/{H}/further/down/DSC_0001.NEF", True),   # any depth
        (f"D:\\Photos\\2011 Wyoming\\{H}\\DSC_0001.NEF", True),  # windows paths
        (f"{H.upper()}/DSC_0001.NEF", True),                     # case
        (f"  {H}  /DSC_0001.NEF", True),                         # stray spaces
        ("2011 Wyoming/DSC_0001.NEF", False),
        # near misses that must NOT be hidden
        (f"{H}_backup/DSC_0001.NEF", False),
        (f"my_{H}/DSC_0001.NEF", False),
        (f"2011 Wyoming/{H}.NEF", False),        # a FILE by that name is not a folder
        ("", False), (None, False)):
    got = ps.is_hidden(path)
    check(f"{str(path)[:44]!r} -> {want}", got == want, "" if got == want else f"got {got}")

print("\n=== end to end ===")
LIB = SCRATCH / "hid_lib"; OUT = SCRATCH / "hid_out"
for d in (LIB, OUT):
    shutil.rmtree(d, ignore_errors=True)
rng = np.random.default_rng(21)


def shoot(folder: Path, n: int, tag: int):
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        im = Image.fromarray(rng.integers(0, 255, (10, 15, 3), dtype=np.uint8)) \
                  .resize((800, 560), Image.BICUBIC)
        ex = im.getexif()
        ex.get_ifd(0x8769)[36867] = f"2011:06:28 {8 + i % 10:02d}:00:00"
        im.save(folder / f"IMG_{tag}{i:03d}.JPG", "JPEG", quality=88, exif=ex)


shoot(LIB / "2011-06-28 - Wyoming", 20, 1)
shoot(LIB / "2010-03-12 - Arches", 20, 2)
SECRET = LIB / "2010-03-12 - Arches" / "hide_from_photo_scout"
shoot(SECRET, 6, 9)
shoot(SECRET / "even deeper", 4, 8)


class FakeScorer:
    def __init__(self, *a, **k): self.n = 0
    def score(self, img, detail=None):
        self.n += 1
        return {"laion_raw": float(np.clip(5.0 + np.sin(self.n * 1.7) * 0.6, 3.9, 6.1)),
                "musiq_raw": float(np.clip(4.9 + np.cos(self.n * 1.1) * 0.5, 3.1, 6.2)),
                "subject_score": 95.0, "subject_label": ps.PRIMARY_PROMPTS[0][1],
                "subject_tier": "primary"}


ps.Scorer = FakeScorer
ps.DEFAULT_OUT_DIR = OUT
pg.ps.DEFAULT_OUT_DIR = OUT

found = [str(p) for p in ps.iter_media(LIB, None)]
check("the walker finds the visible photographs", len(found) == 40, str(len(found)))
check("and none of the hidden ones",
      not any("hide_from_photo_scout" in f for f in found),
      str([f for f in found if "hide_from_photo_scout" in f][:2]))
check("including the ones nested deeper inside it",
      not any("even deeper" in f for f in found))

buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    ps.main(["--root", str(LIB)])
log = buf.getvalue()
check("it says which folder it skipped", "hide_from_photo_scout" in log,
      [l for l in log.splitlines() if "Hidden" in l][:1])

db = sqlite3.connect(OUT / "scores.sqlite3"); db.row_factory = sqlite3.Row
rows = db.execute("SELECT * FROM photos").fetchall()
check("nothing hidden was scored", len(rows) == 40, str(len(rows)))
check("no hidden path in the database",
      not any("hide_from_photo_scout" in (r["path"] or "") for r in rows))

h = (OUT / "report.html").read_text(encoding="utf-8")
check("no hidden photograph in the report",
      "IMG_9000" not in h and "IMG_8000" not in h)

print("\n=== hiding photographs that were ALREADY scored ===")
# This is the real use: the library is scored, then you decide to hide a folder.
# Nothing should need rescoring.
LIB2 = SCRATCH / "hid_lib2"; OUT2 = SCRATCH / "hid_out2"
for d in (LIB2, OUT2):
    shutil.rmtree(d, ignore_errors=True)
shoot(LIB2 / "2011-06-28 - Wyoming", 20, 1)
PRIVATE = LIB2 / "2011-06-28 - Wyoming" / "Private"
shoot(PRIVATE, 12, 7)
ps.DEFAULT_OUT_DIR = OUT2
pg.ps.DEFAULT_OUT_DIR = OUT2
with contextlib.redirect_stdout(io.StringIO()):
    ps.main(["--root", str(LIB2)])

db2 = sqlite3.connect(OUT2 / "scores.sqlite3"); db2.row_factory = sqlite3.Row
before = db2.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
h = (OUT2 / "report.html").read_text(encoding="utf-8")
check("everything is scored to begin with", before == 32, str(before))
check("and the private folder is in the report", "IMG_7000" in h)

# Now rename it. No rescore - just build the reports again.
PRIVATE.rename(LIB2 / "2011-06-28 - Wyoming" / "hide_from_photo_scout")
cache = ps.Cache(OUT2 / "scores.sqlite3")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    ps.build_reports(cache, OUT2, LIB2)
log2 = buf.getvalue()
h = (OUT2 / "report.html").read_text(encoding="utf-8")
csv = (OUT2 / "report.csv").read_text(encoding="utf-8-sig")
check("the report drops them with no rescore", "IMG_7000" not in h)
check("so does the csv", "IMG_7000" not in csv)
check("the visible photographs are untouched", "IMG_1000" in h)
check("and it says how many it left out, and why",
      "12 photographs are no longer where they were scored" in log2,
      [l for l in log2.splitlines() if "Hidden" in l][:1])
check("their rows are still in the database, not deleted",
      db2.execute("SELECT COUNT(*) FROM photos").fetchone()[0] == before)
check("nothing was moved or deleted on disk",
      len(list((LIB2 / "2011-06-28 - Wyoming" / "hide_from_photo_scout").iterdir())) == 12)

print("\n--- a full rescan agrees")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    ps.main(["--root", str(LIB2)])
rescan = buf.getvalue()
check("a normal rescan also leaves them out",
      "IMG_7000" not in (OUT2 / "report.html").read_text(encoding="utf-8"))
check("and does not rescore anything inside the hidden folder",
      "hide_from_photo_scout" in rescan)

print("\n--- an unplugged drive does not empty the report")
# The dangerous branch: if the library is unreachable, EVERY file looks missing.
# It must fall back to the database rather than reporting that nothing exists.
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    kept = ps.filter_hidden(cache.all_rows(), SCRATCH / "definitely-not-mounted")
gone = buf.getvalue()
check("nothing is dropped when the library cannot be reached",
      len(kept) == before, f"{len(kept)} of {before}")
check("and it says so plainly", "not reachable" in gone,
      [l for l in gone.splitlines()][:1])

print("\n--- and un-hiding is just as immediate")
(LIB2 / "2011-06-28 - Wyoming" / "hide_from_photo_scout").rename(PRIVATE)
with contextlib.redirect_stdout(io.StringIO()):
    ps.build_reports(cache, OUT2, LIB2)
check("renaming the folder back restores them, still with no rescore",
      "IMG_7000" in (OUT2 / "report.html").read_text(encoding="utf-8"))
cache.close() if hasattr(cache, "close") else None

print("\n=== the Ghost page honors it too ===")
PRIVATE.rename(LIB2 / "2011-06-28 - Wyoming" / "hide_from_photo_scout")
with contextlib.redirect_stdout(io.StringIO()):
    ps.build_reports(ps.Cache(OUT2 / "scores.sqlite3"), OUT2, LIB2)
items = pg.load_shortlist(OUT2 / "scores.sqlite3", OUT2, LIB2)
check("the shortlist excludes hidden photographs",
      not any("IMG_7" in i["filename"] for i in items),
      str([i["filename"] for i in items if "IMG_7" in i["filename"]][:3]))
check("and still contains the visible ones", len(items) > 0, str(len(items)))

buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = pg.main(["--site", "https://example.com", "--out", str(OUT2),
                  "--manifest", str(SCRATCH / "hid_manifest.sqlite3"),
                  "--dry-run", "--emit-html", "hid.html"])
page = (OUT2 / "hid.html").read_text(encoding="utf-8")
check("publish succeeds", rc == 0, f"rc={rc}")
check("no hidden photograph reaches the published markup", "IMG_7000" not in page)
check("no hidden folder name leaks into it", "hide_from_photo_scout" not in page)

print("\n--- the Ghost shortlist and originals that have gone")
db2 = OUT2 / "scores.sqlite3"


def shortlist(*root):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        got = pg.load_shortlist(db2, OUT2, *root)
    return got, buf.getvalue()


full, note = shortlist()
renamed = int(note.split("Left out: ")[1].split()[0]) if "Left out: " in note else 0
hidden_short = sqlite3.connect(db2).execute(
    "SELECT COUNT(*) FROM photos WHERE verdict IN ('TOP PICK', 'STRONG') AND dup_of IS NULL "
    "AND path LIKE ?", (f"%{PRIVATE.name}%",)).fetchone()[0]
check("rows whose folder was renamed to hide it count as gone, as in the report",
      renamed == hidden_short > 0, f"{renamed} of {hidden_short}: {note.strip().splitlines()[-1:]}")
check("without a root, each row's library is worked out from its paths",
      len(full) == len(items) and all(i["rel_path"] in {j["rel_path"] for j in items} for i in full))
gone_src = next(r for r in sqlite3.connect(db2).execute(
    "SELECT path FROM photos WHERE rel_path = ?", (full[0]["rel_path"],)))[0]
away = SCRATCH / "hid_moved_away.jpg"
Path(gone_src).rename(away)
fewer, note = shortlist()
check("a photograph moved out of the library is left out",
      len(fewer) == len(full) - 1 and full[0]["photo_id"] not in {i["photo_id"] for i in fewer})
check("and the log counts it", f"Left out: {renamed + 1} photograph(s) no longer where they were scored" in note,
      note.strip().splitlines()[-1:])
UNPLUGGED = SCRATCH / "hid_lib2_unplugged"
shutil.rmtree(UNPLUGGED, ignore_errors=True)
LIB2.rename(UNPLUGGED)
try:
    for root in ((), (LIB2,)):
        try:
            shortlist(*root)
            raised = None
        except pg.LibraryUnreachable as exc:
            raised = exc
        check("an unplugged library refuses the shortlist" + (" (named outright)" if root else ""),
              raised is not None and raised.folders and str(LIB2) in raised.folders[0], raised)
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = pg.main(["--site", "https://example.com", "--out", str(OUT2),
                      "--manifest", str(SCRATCH / "hid_manifest.sqlite3"),
                      "--dry-run", "--emit-html", "unplugged.html"])
    msg = buf.getvalue()
    check("so publishing stops, saying why, with nothing written",
          rc == 2 and "can't be reached" in msg and "Nothing was published" in msg
          and not (OUT2 / "unplugged.html").exists(), msg.strip().splitlines()[-4:])
finally:
    UNPLUGGED.rename(LIB2)
    away.rename(gone_src)
back, note = shortlist()
check("put back, the photograph returns", len(back) == len(full)
      and f"Left out: {renamed} photograph" in note)

print("\n=== video editors' cache folders ===")
for name, want in (
        ("Adobe Premiere Pro Preview Files", True), ("adobe premiere pro video previews", True),
        ("Adobe Premiere Pro Audio Previews", True), ("Adobe Premiere Pro Auto-Save", True),
        ("Media Cache Files", True), ("MEDIA CACHE", True), ("Peak Files", True),
        ("Adobe After Effects Disk Cache", True), ("CacheClip", True),
        ("Audition for Solar Commercial.PRV", True), ("project.prv", True),
        # near misses that must NOT be skipped
        (".prv", False), ("Media", False), ("Media Cache Notes", False),
        ("My Peak Files", False), ("CacheClips", False), ("Previews", False),
        ("Proxy", False), ("Render Files", False), ("2016 PRV shoot", False)):
    got = ps.is_editor_cache_dir(name)
    check(f"folder {name!r} -> {want}", got == want, "" if got == want else f"got {got}")
for path, want in (
        ("Proj/Adobe Premiere Pro Preview Files/Proj.PRV/Rendered - 1.mov", True),
        ("D:\\Photos\\Proj\\Media Cache Files\\clip.mp4", True),
        ("Shoot/CacheClip/a.mov", True),
        ("Shoot/a.mov", False),
        ("Shoot/Media Cache", False),        # a FILE by that name is not a folder
        ("Shoot/clip.prv", False)):
    got = ps.is_hidden(path)
    check(f"{path[:48]!r} -> {want}", got == want, "" if got == want else f"got {got}")

LIB3, OUT3 = SCRATCH / "hid_lib3", SCRATCH / "hid_out3"
for d in (LIB3, OUT3):
    shutil.rmtree(d, ignore_errors=True)
shoot(LIB3 / "2016-09-13 - Commercial", 20, 3)
for i, sub in enumerate(("Adobe Premiere Pro Preview Files/Commercial.PRV", "Media Cache Files",
                         "CacheClip/deep/er")):
    shoot(LIB3 / "2016-09-13 - Commercial" / sub, 2, 4 + i)
shoot(LIB3 / "2016-09-13 - Commercial" / "Media Cache Notes", 3, 7)   # an ordinary folder

buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    found = [str(p) for p in ps.iter_media(LIB3, None)]
check("the walker skips every cache folder, at any depth",
      len(found) == 23 and not any(x in f for f in found
                                   for x in ("Preview Files", "Cache Files", "CacheClip")),
      str(len(found)))
check("and keeps an ordinary folder with a similar name",
      sum("Media Cache Notes" in f for f in found) == 3)
skipped = [ln for ln in buf.getvalue().splitlines() if "(video editor cache)" in ln]
(LIB3 / "2016-09-13 - Commercial" / "._IMG_3000.JPG").write_bytes(b"\x00\x05\x16\x07 not a picture")
buf2 = io.StringIO()
with contextlib.redirect_stdout(buf2):
    found2 = [str(p) for p in ps.iter_media(LIB3, None)]
check("a macOS '._' metadata file is not taken for a photograph",
      len(found2) == 23 and not any(Path(f).name.startswith("._") for f in found2)
      and "1 macOS metadata file(s)" in buf2.getvalue(), buf2.getvalue()[-200:])
(LIB3 / "2016-09-13 - Commercial" / "._IMG_3000.JPG").unlink()
check("is_apple_double matches the twin, never an ordinary or dot-named file",
      ps.is_apple_double("._DSC_0097.NEF") and ps.is_apple_double(r"D:\Photos\x\._a.jpg")
      and not any(ps.is_apple_double(n) for n in ("DSC_0097.NEF", ".hidden.jpg", "a._b.jpg", "", None)))
check("and says which folders it skipped, once each",
      len(skipped) == 3 and any("Adobe Premiere Pro Preview Files" in ln for ln in skipped),
      skipped)

print("\n--- caches scored by an earlier run")
# A library scored before this existed has cache files in its database. They
# leave the reports at once, with no rescore, just as a hidden folder does.
shutil.rmtree(LIB3, ignore_errors=True)
shoot(LIB3 / "2016-09-13 - Commercial", 20, 3)
shoot(LIB3 / "2016-09-13 - Commercial" / "Media Cache Files", 6, 5)
ps.DEFAULT_OUT_DIR = OUT3
pg.ps.DEFAULT_OUT_DIR = OUT3
# The earlier run, from before the skip list: cache folders not recognized.
real_check = ps.is_editor_cache_dir
ps.is_editor_cache_dir = lambda name: False
with contextlib.redirect_stdout(io.StringIO()):
    ps.main(["--root", str(LIB3)])
check("an older version scored the cache's files",
      "IMG_5000" in (OUT3 / "report.html").read_text(encoding="utf-8"))
ps.is_editor_cache_dir = real_check
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    ps.build_reports(ps.Cache(OUT3 / "scores.sqlite3"), OUT3, LIB3)
log3 = buf.getvalue()
report3 = (OUT3 / "report.html").read_text(encoding="utf-8")
con3 = sqlite3.connect(OUT3 / "scores.sqlite3")
con3.execute("INSERT INTO photos (path, rel_path, folder, filename, error) VALUES (?,?,?,?,?)",
             (str(LIB3 / "2016-09-13 - Commercial" / "._IMG_3001.JPG"),
              "2016-09-13 - Commercial/._IMG_3001.JPG", "2016-09-13 - Commercial",
              "._IMG_3001.JPG", "LibRawFileUnsupportedError: not RAW"))
con3.commit()
con3.close()
twin = LIB3 / "2016-09-13 - Commercial" / "._IMG_3001.JPG"
twin.write_bytes(b"\x00\x05\x16\x07")          # on disk, so only its name can leave it out
with contextlib.redirect_stdout(io.StringIO()):
    kept3 = ps.filter_hidden(ps.Cache(OUT3 / "scores.sqlite3").all_rows(), LIB3)
twin.unlink()
check("a '._' file an earlier run tried to score is left out of the reports",
      not any(r["filename"].startswith("._") for r in kept3) and len(kept3) > 0)
check("the report drops them with no rescore",
      "IMG_5000" not in report3 and "IMG_3000" in report3)
check("and the log says they came from a cache folder, not a hidden one",
      "images from video editor cache folders left out" in log3
      and "under hide_from_photo_scout" not in log3,
      [ln for ln in log3.splitlines() if "Hidden" in ln])
# Too few photographs here for a curve, so bands loose enough that everything
# shown makes the shortlist; what matters is which photographs are left out.
_FLOORS = ("TOP_PICK_MIN_AESTHETIC_LAION", "STRONG_MIN_AESTHETIC_LAION",
           "TOP_PICK_MIN_AESTHETIC_MUSIQ", "STRONG_MIN_AESTHETIC_MUSIQ")
_bands, _floors = ps.SHIPPED["VERDICT_BANDS"], [getattr(ps, n) for n in _FLOORS]
ps.SHIPPED["VERDICT_BANDS"] = [(0.0, "TOP PICK"), (-1.0, "STRONG"), (-2.0, "MAYBE"), (-3.0, "PASS")]
for n in _FLOORS:
    setattr(ps, n, None)
try:
    items = pg.load_shortlist(OUT3 / "scores.sqlite3", OUT3, LIB3)
finally:
    ps.SHIPPED["VERDICT_BANDS"] = _bands
    for n, v in zip(_FLOORS, _floors):
        setattr(ps, n, v)
check("the Ghost shortlist leaves them out too",
      items and not any(i["filename"].startswith("IMG_5") for i in items)
      and any(i["filename"].startswith("IMG_3") for i in items), len(items))
for d in (LIB3, OUT3):
    shutil.rmtree(d, ignore_errors=True)

print("\n=== a deleted or hidden photograph does not keep its near-copies out ===")
LIB4 = SCRATCH / "hid_lib4"; OUT4 = SCRATCH / "hid_out4"
for d in (LIB4, OUT4):
    shutil.rmtree(d, ignore_errors=True)
shoot(LIB4 / "Arches", 1, 5)
first = next((LIB4 / "Arches").iterdir())
for i in (1, 2):
    shutil.copy(first, first.with_name(f"COPY_{i}.JPG"))
def shown4():
    import csv as _c
    with open(OUT4 / "report.csv", encoding="utf-8-sig") as fh:
        return {r["filename"]: bool(r["dup_of"]) for r in _c.DictReader(fh)}
def run4(*a):
    with contextlib.redirect_stdout(io.StringIO()):
        return ps.main(["--root", str(LIB4), "--out", str(OUT4), *a])
run4()
was = shown4()
check("three copies, one shown", sorted(was.values()) == [False, True, True], str(was))
keeper = next(n for n, dup in was.items() if not dup)
(LIB4 / "Arches" / keeper).unlink()
run4("--report-only")
now = shown4()
check("the one shown is deleted: another takes its place",
      keeper not in now and sorted(now.values()) == [False, True], str(now))
keeper = next(n for n, dup in now.items() if not dup)
(LIB4 / "Arches" / "hide_from_photo_scout").mkdir()
(LIB4 / "Arches" / keeper).rename(LIB4 / "Arches" / "hide_from_photo_scout" / keeper)
run4()
check("and the same when it is hidden instead", list(shown4().values()) == [False], str(shown4()))

print("\n" + ("ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED"))
sys.exit(0 if ok else 1)

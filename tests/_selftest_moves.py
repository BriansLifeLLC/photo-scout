"""
Photographs that move, and libraries that share names.

Checked here: that two libraries with the same folder and file names get ids of
their own, while one scored before there were library codes keeps the ids it
published; that a renamed photograph or clip keeps its scores, tags, hiding,
pictures and id without being scored again, even when names are traded; that
copies, edits and look-alikes are not mistaken for it; and that a whole library
can go to another folder, with new photographs and renames on the way.
"""
import contextlib
import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
from pathlib import Path

import numpy as np

from _shared import Bench, check, finish, save_photo, scorer  # noqa: E402
from _scratch import scratch                                  # noqa: E402
SCRATCH = scratch("moves")
import photo_scout as ps                                      # noqa: E402

scored, asked = [], []


class Counting(scorer(6.6, 6.4)):
    def score(self, img, detail=None):
        scored.append(1)
        return super().score(img, detail)


A, B = "2024 Arches", "2024 Zion"
benches = iter(range(99))


def bench(folders=(A, A, A, B, B, B), seed=7):
    b = Bench(SCRATCH / f"b{next(benches)}", list(folders), Counting, all_top=True, seed=seed)
    return b


def scout(b, *a, root=None, typed=None, alone=False):
    """
    Exit code, log, and how many images the models were run on. Runs with --yes,
    unless something is typed or it is left alone to ask.
    """
    buf, n = io.StringIO(), len(scored)
    if typed is not None:
        ps.input = lambda q: asked.append(q) or typed
    try:
        with b._in_place(), contextlib.redirect_stdout(buf):
            rc = ps.main([*(("--root", str(root)) if root else ()), "--no-calibrate",
                          *(() if alone or typed is not None else ("--yes",)), *a])
    finally:
        if typed is not None:
            del ps.input
    return rc, buf.getvalue(), len(scored) - n


def rows(b):
    with contextlib.closing(sqlite3.connect(b.out / "scores.sqlite3")) as conn:
        conn.row_factory = sqlite3.Row
        return {r["path"]: dict(r) for r in conn.execute("SELECT * FROM photos")}


def ids(b):
    lib = ps.load_library(b.out)
    return {r["rel_path"].replace("\\", "/"): lib.photo_id(r["rel_path"]) for r in rows(b).values()}


def tags(b):
    return json.loads((b.out / "tags.json").read_text(encoding="utf-8"))


def pictures(b):
    """Whether every row has its own thumbnail and preview, and none are left over."""
    want = {ps.thumb_name(p) for p in rows(b)}
    return all({f.name for f in (b.out / d).iterdir()} == want for d in ("thumbs", "previews"))


def fingerprints(folder):
    return sorted((str(p.relative_to(folder)), hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
                  for p in folder.rglob("*") if p.is_file())


print("=== two libraries with the same names ===")
one, two = bench(seed=1), bench(seed=2)
for b in (one, two):
    rc, log, n = scout(b, root=b.lib)
    check("a new library is scored", rc == 0 and n == 6, log[-400:])
check("the same path in each has an id of its own", ids(one).keys() == ids(two).keys()
      and not set(ids(one).values()) & set(ids(two).values()))
check("(before, they would have been the same)", ps.photo_id_for(f"{A}/DSC_0000.JPG")
      not in set(ids(one).values()) | set(ids(two).values()))
was = ids(one)
scout(one, "--rescore")
check("they stay the same from run to run", ids(one) == was)
rc, log, n = scout(one, "--reset", "--yes")
check("and through --reset, which says nothing odd about the file", rc == 0 and ids(one) == was
      and ps.LIBRARY_FILE not in log, log[:900])
html = one.publish()[2]
check("a gallery uses them", html and all(i in html for i in was.values()))

print("\n=== a library from before there were codes ===")
old = bench()
scout(old, root=old.lib)
(old.out / ps.LIBRARY_FILE).unlink()
check("keeps the ids it published", all(i == ps.photo_id_for(rel) for rel, i in ids(old).items()))
check("published before the next scan, too", ps.photo_id_for(f"{A}/DSC_0000.JPG") in old.publish()[2])
legacy = ids(old)
scout(old)
check("and after it", (old.out / ps.LIBRARY_FILE).exists() and ids(old) == legacy)
(old.out / ps.LIBRARY_FILE).unlink()
scout(old, "--reset", "--yes")
check("and if the first thing it does is --reset", ids(old) == legacy)

print("\n=== renaming ===")
b = old
before = rows(b)
pa = {n: b.lib / A / f"DSC_{n:04d}.JPG" for n in range(3)}
pb = {n: b.lib / B / f"DSC_{n:04d}.JPG" for n in range(3, 6)}
b.save_tags({str(pa[0]): ["Lake"], "hidden_photos": [str(pa[1])]})
scout(b, "--report-only")
check("(one is hidden)", len(b.table()) == 5)
(b.lib / A).rename(b.lib / "2024 Arches, Utah")
NEW = b.lib / "2024 Arches, Utah"
pb[3].rename(b.lib / B / "sunset.jpg")
library = fingerprints(b.lib)
rc, log, n = scout(b)
now = rows(b)
check("a renamed folder and a renamed photograph are not scored again", rc == 0 and n == 0, log[-600:])
check("and the log says what moved", "4 photograph(s)" in log and "2024 Arches  ->  2024 Arches, Utah  (3)" in log
      and "sunset.jpg" in log, log)
check("no rows are left at the old paths", set(now) == {str(NEW / f"DSC_{i:04d}.JPG") for i in range(3)}
      | {str(b.lib / B / "sunset.jpg"), str(pb[4]), str(pb[5])})
skip = ("path", "rel_path", "folder", "filename", "dup_of")
check("everything measured came along", all(
    {k: v for k, v in now[str(NEW / p.name)].items() if k not in skip}
    == {k: v for k, v in before[str(p)].items() if k not in skip} for p in pa.values()))
check("with the folder and the file name as they are now", now[str(NEW / "DSC_0000.JPG")]["folder"] == NEW.name
      and now[str(b.lib / B / "sunset.jpg")]["filename"] == "sunset.jpg")
check("so did the thumbnails and previews", pictures(b))
check("and the tags and the hidden photograph", tags(b) == {str(NEW / "DSC_0000.JPG"): ["Lake"],
      "hidden_photos": [str(NEW / "DSC_0001.JPG")]}, str(tags(b)))
check("which stays out of the CSV", len(b.table()) == 5 and "DSC_0001.JPG" not in b.table()
      and "no longer" not in log, log[-900:])
check("the ids did not change", sorted(ids(b).values()) == sorted(legacy.values())
      and ids(b)[f"{NEW.name}/DSC_0002.JPG"] == legacy[f"{A}/DSC_0002.JPG"])
page = b.publish()[2]
check("so a gallery has the same ids, less the hidden one", legacy[f"{A}/DSC_0000.JPG"] in page
      and legacy[f"{A}/DSC_0001.JPG"] not in page)
check("the library itself was not touched", fingerprints(b.lib) == library)
rc, log, n = scout(b)
check("the next run has nothing to say", n == 0 and "Renamed:" not in log)
NEW.rename(b.lib / "Arches")
NEW = b.lib / "Arches"
scout(b)
check("renamed again, they still have their first ids", sorted(ids(b).values()) == sorted(legacy.values()))

print("\n=== tags saved from an earlier report ===")
b.save_tags({str(pa[2]): ["Old page"], "hidden_photos": [str(pa[1])]})
rc, log, n = scout(b, "--report-only")
check("are brought up to date", tags(b) == {str(NEW / "DSC_0002.JPG"): ["Old page"],
      "hidden_photos": [str(NEW / "DSC_0001.JPG")]} and "brought up to date" in log, str(tags(b)))
b.save_tags({"hidden_photos": [str(pa[1])]})
page = b.publish()[2]
check("when publishing as well, so nothing hidden gets out", legacy[f"{A}/DSC_0001.JPG"] not in page)

print("\n=== a new photograph at an old path ===")
(b.lib / A).mkdir()
save_photo(np.random.default_rng(99), pa[0])
rc, log, n = scout(b)
every = ids(b)
check("is scored, and gets an id of its own", n == 1 and len(set(every.values())) == 7
      and every[f"{A}/DSC_0000.JPG"] != legacy[f"{A}/DSC_0000.JPG"], log[-400:])
check("the renamed one keeps the first", every["Arches/DSC_0000.JPG"] == legacy[f"{A}/DSC_0000.JPG"])

print("\n=== trading names ===")
b = bench()
scout(b, root=b.lib)
first, old_rows = ids(b), rows(b)
x, y = b.lib / A / "DSC_0000.JPG", b.lib / A / "DSC_0001.JPG"
b.save_tags({str(x): ["X"], "hidden_photos": [str(x)]})
thumb = {p: (b.out / "thumbs" / ps.thumb_name(p)).read_bytes() for p in (x, y)}
x.rename(b.lib / "t"); y.rename(x); (b.lib / "t").rename(y)
rc, log, n = scout(b)
check("two that swap are followed, not scored", rc == 0 and n == 0, log[-500:])
check("each with its own id", ids(b)[f"{A}/DSC_0000.JPG"] == first[f"{A}/DSC_0001.JPG"]
      and ids(b)[f"{A}/DSC_0001.JPG"] == first[f"{A}/DSC_0000.JPG"])
check("its own results and picture", rows(b)[str(y)]["phash"] == old_rows[str(x)]["phash"]
      and (b.out / "thumbs" / ps.thumb_name(y)).read_bytes() == thumb[x] and pictures(b))
check("and its own tags: the hidden one is still the hidden one", tags(b) == {
      str(y): ["X"], "hidden_photos": [str(y)]} and "DSC_0001.JPG" not in b.table(), str(tags(b)))
# Renumbering: 3 -> 4 -> 5 -> 6, every name but the last taken over from another.
folder = b.lib / B
for i in (5, 4, 3):
    (folder / f"DSC_{i:04d}.JPG").rename(folder / f"DSC_{i + 1:04d}.JPG")
rc, log, n = scout(b)
check("so is a folder numbered again", n == 0 and pictures(b) and all(
      ids(b)[f"{B}/DSC_{i + 1:04d}.JPG"] == first[f"{B}/DSC_{i:04d}.JPG"] for i in (3, 4, 5)), log[-500:])
x.replace(y)
# A power cut just before the database is updated: run again, it all still fits.
move, ps.Cache.move = ps.Cache.move, lambda *a: (_ for _ in ()).throw(KeyboardInterrupt)
try:
    scout(b)
except KeyboardInterrupt:
    pass
ps.Cache.move = move
rc, log, n = scout(b)
check("one put in the place of another: its own id, and the other's row is gone", n == 0
      and ids(b)[f"{A}/DSC_0001.JPG"] == first[f"{A}/DSC_0001.JPG"] and len(rows(b)) == 5 and "DSC_0000.JPG"
      not in b.table(), log[-500:])

print("\n=== what is not a rename ===")
b = bench()
scout(b, root=b.lib)
first = ids(b)
src = b.lib / A / "DSC_0000.JPG"
shutil.copy2(src, b.lib / B / "copy.jpg")
rc, log, n = scout(b)
check("a copy: scored, with an id of its own", n == 1 and "Renamed:" not in log
      and ids(b)[f"{A}/DSC_0000.JPG"] == first[f"{A}/DSC_0000.JPG"] and len(set(ids(b).values())) == 7)
save_photo(np.random.default_rng(5), b.lib / A / "DSC_0001.JPG")
rc, log, n = scout(b)
check("an edit in place: scored again, and keeps its id", n == 1 and ids(b)[f"{A}/DSC_0001.JPG"]
      == first[f"{A}/DSC_0001.JPG"])
# The same size and time, and a different photograph.
victim = b.lib / B / "DSC_0003.JPG"
st = victim.stat()
other = b.lib / B / "other.jpg"
save_photo(np.random.default_rng(123), other, (520, 700))
other.write_bytes(other.read_bytes().ljust(st.st_size, b"\0"))
if other.stat().st_size == st.st_size:
    os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
    victim.unlink()
    rc, log, n = scout(b)
    check("a different picture of the same size and time", n == 1 and "Renamed:" not in log
          and ids(b)[f"{B}/other.jpg"] != first[f"{B}/DSC_0003.JPG"], log[-400:])
else:
    check("(the stand-in came out larger than the original)", False)
for name in ("one.jpg", "two.jpg"):
    shutil.copy2(src, b.lib / name)
src.unlink()
(b.lib / B / "copy.jpg").unlink()
rc, log, n = scout(b)
check("two that could be either of two: neither is guessed at", "Renamed:" not in log
      and "could each be one of several" in log and n == 2, log[-700:])
(b.lib / B).rename(b.lib / ps.HIDE_DIR_NAME)
rc, log, n = scout(b)
check("a folder renamed to hide it is left out, not followed", n == 0 and "Renamed:" not in log
      and not any(ps.HIDE_DIR_NAME in p for p in rows(b)) and "DSC_0004.JPG" not in b.table(), log[-500:])

print("\n=== it asks first ===")
b = bench()
scout(b, root=b.lib)
first, before, tag_text = ids(b), rows(b), json.dumps({"hidden_photos": [str(b.lib / A / "DSC_0000.JPG")]})
(b.out / "tags.json").write_text(tag_text, encoding="utf-8")
asked.clear()
scout(b, typed="no")
check("nothing renamed, nothing asked", not asked)
(b.lib / A).rename(b.lib / "Arches")
held = (b.out / ps.LIBRARY_FILE).read_bytes()
for typed in ("no", "", "y"):
    rc, log, n = scout(b, typed=typed)
    check(f"{typed or 'just Enter'!r}: stops, changing nothing", rc == 1 and n == 0 and rows(b) == before
          and (b.out / ps.LIBRARY_FILE).read_bytes() == held and pictures(b)
          and (b.out / "tags.json").read_text(encoding="utf-8") == tag_text
          and "Stopped. Nothing was changed." in log, log[-500:])
check("it says what it found before asking", f"{A}  ->  Arches  (3)" in log and asked and "'new'" in asked[-1], log)
real_stdin, sys.stdin = sys.stdin, io.StringIO("")
rc, log, n = scout(b, alone=True)
sys.stdin = real_stdin
check("nobody there: stops, and says to add --yes", rc == 1 and rows(b) == before and "Add --yes" in log, log[-500:])
rc, log, n = scout(b, typed="YES ")
check("yes: they are kept", rc == 0 and n == 0 and sorted(ids(b).values()) == sorted(first.values()), log[-500:])
(b.lib / B).rename(b.lib / "Zion")
rc, log, n = scout(b, typed="new")
check("new: they are scored again, with ids of their own", rc == 0 and n == 3
      and ids(b)["Zion/DSC_0003.JPG"] not in first.values(), log[-500:])
asked.clear()
scout(b, typed="no")
check("and it does not ask again", not asked)

print("\n=== files that cannot be read ===")
b = bench()
scout(b, root=b.lib)
(b.out / "tags.json").write_text("{oops", encoding="utf-8")
(b.lib / A).rename(b.lib / "Moved")
before = rows(b)
rc, log, n = scout(b)
check("a broken tags.json: stops, since it can't tell what is hidden", rc == 1 and n == 0
      and rows(b) == before and "Could not read tags.json" in log, log[-500:])
b.save_tags({})
check("mended, the next run picks it up", scout(b)[2] == 0 and len(b.table()) == 6)
good = (b.out / ps.LIBRARY_FILE).read_text(encoding="utf-8")
for bad in ("{oops", "[]", '{"code": 1, "ids": {}, "moved": {}, "was_at": []}', '{"code": "a"}'):
    (b.out / ps.LIBRARY_FILE).write_text(bad, encoding="utf-8")
    rc, log, n = scout(b)
    rc2, log2, page = b.publish()
    check(f"library.json with {bad[:12]!r}: neither script goes on", rc == 2 and rc2 == 2 and page is None
          and "Could not read library.json" in log and "Could not read library.json" in log2
          and (b.out / ps.LIBRARY_FILE).read_text(encoding="utf-8") == bad, log + log2)
(b.out / ps.LIBRARY_FILE).write_text(good, encoding="utf-8")

print("\n=== the whole library somewhere else ===")
b = bench()
scout(b, root=b.lib)
first = ids(b)
b.save_tags({str(b.lib / A / "DSC_0000.JPG"): ["Lake"], "hidden_photos": [str(b.lib / B / "DSC_0004.JPG")]})
scout(b, "--report-only")
HOME = b.base / "Photos New"
b.lib.rename(HOME)
rc, log, n = scout(b, "--report-only")
check("at the old place, the advice is to give the new one", rc == 0 and "is not reachable" in log
      and "give its new place with --root" in log and "hidden photograph(s) in tags.json" not in log, log[-900:])
typo = b.base / "typo"
typo.mkdir()
save_photo(np.random.default_rng(3), typo / "DSC_0000.JPG")
before = rows(b)
rc, log, n = scout(b, root=typo)
check("a folder without them is refused, changing nothing", rc == 2 and n == 0 and rows(b) == before
      and "already holds the scores" in log and "fewer than half" in log, log)
(HOME / "2025 New").mkdir()
save_photo(np.random.default_rng(4), HOME / "2025 New" / "NEW.JPG")
(HOME / A).rename(HOME / "Arches")
(HOME / B / "DSC_0005.JPG").unlink()
rc, log, n = scout(b, root=HOME)
check("with a new folder, a renamed one and one deleted: only the new photograph is scored",
      rc == 0 and n == 1, log[-900:])
check("the log says it moved", f"library was {b.lib}" in log and "3 photograph(s)" in log, log)
written = max((b.out / ps.LOG_DIR).glob("*.log")).read_text(encoding="utf-8")
check("so does the log file, and the summary times it", f"from {b.lib} to {HOME}" in written
      and "Library move" in written, written[-900:])
check("one library, in the new place", ps.libraries_in(b.out) == [HOME])
check("the ids are the same", all(ids(b)[k.replace(A, "Arches")] == v for k, v in first.items()))
check("tags and hiding followed through both", tags(b) == {str(HOME / "Arches" / "DSC_0000.JPG"): ["Lake"],
      "hidden_photos": [str(HOME / B / "DSC_0004.JPG")]}, str(tags(b)))
check("the report has what is there, less the hidden one", set(b.table()) ==
      {"DSC_0000.JPG", "DSC_0001.JPG", "DSC_0002.JPG", "DSC_0003.JPG", "NEW.JPG"}, str(set(b.table())))
check("with its pictures", pictures(b))
rc, log, n = scout(b)
check("after that --root is not needed", rc == 0 and n == 0 and str(HOME) in log and "Moved:" not in log)
b.save_tags({"hidden_photos": [str(b.lib / A / "DSC_0001.JPG")]})
scout(b, "--report-only")
check("tags saved before the move find their way through both too",
      tags(b) == {"hidden_photos": [str(HOME / "Arches" / "DSC_0001.JPG")]}, str(tags(b)))

print("\n=== a move that loses the dates ===")
SECOND = b.base / "Second"
shutil.copytree(HOME, SECOND, copy_function=shutil.copy)
for p in SECOND.rglob("*.JPG"):
    os.utime(p, (1_600_000_000, 1_600_000_000))
before, home_ids = rows(b), ids(b)
rc, log, n = scout(b, root=SECOND, typed="no")
check("with the old folder still there it asks, and no means no", rc == 2 and rows(b) == before
      and "Nothing was changed" in log, log)
real_stdin, sys.stdin = sys.stdin, io.StringIO("")
rc, log, n = scout(b, root=SECOND, alone=True)
check("with nobody to answer, the same, and it says to add --yes", rc == 2 and rows(b) == before
      and "--yes" in log, log)
sys.stdin = real_stdin
rc, log, n = scout(b, root=SECOND, typed="yes")
check("yes switches, and nothing is scored again", rc == 0 and n == 0 and ids(b) == home_ids
      and ps.libraries_in(b.out) == [SECOND], log[-900:])
rc, log, n = scout(b)
check("nor on the next run", n == 0)

print("\n=== --reset and another folder ===")
THIRD = b.base / "Third"
SECOND.rename(THIRD)
rc, log, n = scout(b, "--reset", "--yes", root=THIRD)
check("the same library, moved: scored again, with its ids and tags", rc == 0 and n == 6
      and {k: v for k, v in home_ids.items() if "0005" not in k} == ids(b)
      and tags(b) == {"hidden_photos": [str(THIRD / "Arches" / "DSC_0001.JPG")]}, str(tags(b)))
rc, log, n = scout(b, "--reset", "--yes", root=two.lib)
check("another library: ids of its own", rc == 0 and n == 6 and not set(ids(b).values()) & set(home_ids.values())
      and not set(ids(b).values()) & set(ids(two).values()))

print("\n=== clips ===")
if ps.have_ffmpeg():
    import subprocess
    b = bench((A,))
    clip = b.lib / A / "MVI_0001.MP4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=12:duration=9",
                    "-pix_fmt", "yuv420p", str(clip)], check=True)
    scout(b, root=b.lib)
    first, was = ids(b), rows(b)
    frames = [p for p in was if ps.VIRTUAL_SEP in p]
    stills = [r["extracted_path"] for r in was.values() if r["extracted_path"]]
    check("(it has frames and stills)", len(frames) > 1 and stills, str(len(frames)))
    b.save_tags({"hidden_photos": [frames[0]]})
    clip.rename(b.lib / "Delicate Arch.mp4")
    rc, log, n = scout(b)
    now = rows(b)
    got = ids(b)
    check("a renamed clip is not sampled again", rc == 0 and n == 0, log[-600:])
    check("its frames keep their ids", all(got[k.replace(f"{A}/MVI_0001.MP4", "Delicate Arch.mp4")] == v
                                           for k, v in first.items()))
    check("its stills move with it", sorted(Path(r["extracted_path"]).is_file() for r in now.values()
          if r["extracted_path"]) == [True] * len(stills) and not any(Path(s).exists() for s in stills))
    check("and are not made again", "Extracted 0" in log, log[-600:])
    check("its frames are named after it", all(r["filename"].startswith("Delicate Arch.mp4 @") for r in now.values()
                                               if r["source_video"]))
    check("the hidden frame stays hidden", tags(b)["hidden_photos"] ==
          [frames[0].replace(str(clip), str(b.lib / "Delicate Arch.mp4"))] and pictures(b))
else:
    print("SKIP  renamed clips, because ffmpeg is not on PATH")

finish()

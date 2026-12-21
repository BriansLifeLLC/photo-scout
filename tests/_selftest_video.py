"""
Video-path verification. Generates real clips with ffmpeg, runs the full
pipeline over a mixed photo+video library, and checks sampling, timestamp
accuracy, frame dedup, full-resolution extraction.

Each clip segment has a known solid color and a white box in a known position,
so an extracted still can be verified two ways: the color proves the seek
landed in the right segment, the box gives phash real structure to work with.
"""
import contextlib, io, re, shutil, sqlite3, subprocess, sys
from pathlib import Path
import numpy as np
from PIL import Image

# The suites live in tests/ but import the scripts from the repository root,
# so ROOT - not this file's own folder - is what goes on sys.path.
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import _tools                                     # noqa: E402
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("video")
_tools.need("ffmpeg", "pillow_heif")
import photo_scout as ps

TMP = SCRATCH / "ps_vid"          # the "library" the script scans
BUILD = SCRATCH / "ps_vid_build"  # scratch for intermediate segments - MUST be
                                   # outside TMP, or dedup correctly merges the
                                   # segments with the concatenated clip
for d in (TMP, BUILD):
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)

# the library is read-only, so output must live OUTSIDE the fixture
OUTDIR = SCRATCH / "ps_vid_out"
shutil.rmtree(OUTDIR, ignore_errors=True)
ps.DEFAULT_OUT_DIR = OUTDIR

W, H = 1280, 720
SEG = 5.0                       # seconds per color segment
EVERY = 3.0                     # sampling interval under test
SEGMENTS = [                    # (hex color, box x, box y)
    ("0xE02020", 100, 100),
    ("0x20C020", 500, 120),
    ("0x2040E0", 900, 300),
    ("0xE0D020", 200, 420),
    ("0xC020C0", 700, 450),
]
EXPECTED_RGB = [(0xE0, 0x20, 0x20), (0x20, 0xC0, 0x20), (0x20, 0x40, 0xE0),
                (0xE0, 0xD0, 0x20), (0xC0, 0x20, 0xC0)]

def ff(args):
    r = subprocess.run(["ffmpeg", "-v", "error", "-y", *args],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(r.stderr[:400])

# --- multi-segment clip: 5 x 5s = 25s ---------------------------------------
parts = []
for i, (col, bx, by) in enumerate(SEGMENTS):
    p = BUILD / f"seg{i}.mp4"
    ff(["-f", "lavfi", "-i", f"color=c={col}:s={W}x{H}:r=25:d={SEG}",
        "-vf", f"drawbox=x={bx}:y={by}:w=220:h=220:color=white@1:t=fill",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-g", "25", str(p)])
    parts.append(p)

concat_list = BUILD / "list.txt"
# Absolute, with forward slashes, which ffmpeg reads the same way everywhere.
# A backslashed Windows path in a concat list is not reliably understood.
concat_list.write_text("".join(f"file '{p.resolve().as_posix()}'\n" for p in parts))
MULTI = TMP / "2019-07-04 - Canyon Drive" / "CLIP_0001.MP4"
MULTI.parent.mkdir(parents=True, exist_ok=True)
# Stamped with a recording time, the way a camera does. CLIP_0002 below is
# deliberately left unstamped, so one clip of each kind goes through the run.
CLIP_CREATED = "2019-07-04T18:23:11.000000Z"
CLIP_TAKEN = "2019-07-04 18:23:11"
ff(["-f", "concat", "-safe", "0", "-i", str(concat_list), "-c", "copy",
    "-metadata", f"creation_time={CLIP_CREATED}", str(MULTI)])

# --- static clip: 12s of one unchanging composition -------------------------
STATIC = TMP / "2019-07-04 - Canyon Drive" / "CLIP_0002.MP4"
ff(["-f", "lavfi", "-i", f"color=c=0x304060:s={W}x{H}:r=25:d=12",
    "-vf", "drawbox=x=400:y=200:w=300:h=250:color=white@1:t=fill",
    "-map_metadata", "-1",          # no recording time at all
    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(STATIC)])

# --- a couple of stills in the same tree, so it's genuinely one mixed pass ---
rng = np.random.default_rng(3)
for i in range(3):
    a = rng.integers(0, 255, (6, 9, 3), dtype=np.uint8)
    Image.fromarray(a).resize((800, 533), Image.BICUBIC).save(
        MULTI.parent / f"DSC_{i:04d}.JPG", "JPEG", quality=92)

print(f"built 2 clips + 3 stills; multi-clip duration "
      f"{ps.probe_duration(MULTI):.2f}s (expect {SEG*len(SEGMENTS):.2f})")

# --- stub the models ---------------------------------------------------------
class FakeScorer:
    def __init__(self, *a, **kw): self.rng = np.random.default_rng(5)
    def score(self, img, detail=None):
        return {"laion_raw": 7.2, "musiq_raw": 5.9, "subject_score": 90.0,
                "subject_label": ps.PRIMARY_PROMPTS[0][1], "subject_tier": "primary"}
ps.Scorer = FakeScorer
ps.VIDEO_EXTRACT_MIN_SCORE = 0.0      # extract every survivor
ps.VIDEO_EXTRACT_MAX_PER_VIDEO = 3    # ...but exercise the per-clip cap

ok = True
def check(label, cond, extra=""):
    global ok
    ok &= bool(cond)
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  {extra}" if extra else ""))

out = OUTDIR

# --- full run ----------------------------------------------------------------
print("\n=== mixed photo + video pass ===")
rc = ps.main(["--root", str(TMP), "--video-every", str(EVERY)])
assert rc == 0

db = sqlite3.connect(out / "scores.sqlite3"); db.row_factory = sqlite3.Row
rows = db.execute("SELECT * FROM photos").fetchall()
frames = [r for r in rows if r["source_type"] == "video_frame"]
photos = [r for r in rows if r["source_type"] == "photo"]
multi = sorted([r for r in frames if r["source_video"] == str(MULTI)],
               key=lambda r: r["timestamp_s"])
static = [r for r in frames if r["source_video"] == str(STATIC)]

check("stills scored alongside video", len(photos) == 3, f"got {len(photos)}")
check("exactly the two clips sampled",
      {r["source_video"] for r in frames} == {str(MULTI), str(STATIC)},
      str(sorted(Path(v).name for v in {r["source_video"] for r in frames})))
# 25s at one frame per 3s -> t=0,3,...,21 on the grid, plus one tail frame
check("multi-clip frame count", len(multi) == 9, f"got {len(multi)}")
check("static-clip frame count", len(static) == 5, f"got {len(static)}")
check("timestamps follow the sampling grid",
      [round(r["timestamp_s"], 3) for r in multi[:8]] == [i * EVERY for i in range(8)],
      str([round(r["timestamp_s"], 2) for r in multi]))
check("tail of the clip is sampled",
      25.0 - multi[-1]["timestamp_s"] < EVERY,
      f"last frame at {multi[-1]['timestamp_s']:.2f}s of 25.00s")
check("no clip is left unsampled", len(frames) > 0 and
      {r["source_video"] for r in frames} == {str(MULTI), str(STATIC)})
check("no frame errors", all(r["error"] is None for r in frames),
      str([r["error"] for r in frames if r["error"]][:1]))
# The timestamp lives in the VIDEO badge on the card (checked below), so the
# note carries only what is specific to the frame: its scores and subject.
check("frames get the same short note as photographs",
      all((r["note"] or "").startswith("Aesthetic ") for r in frames),
      str([r["note"] for r in frames][:1]))
check("without restating what the badge already says",
      not any("Video frame at" in (r["note"] or "") for r in frames))

# virtual path round-trip
base, ts = ps.split_virtual_path(multi[2]["path"])
check("virtual path round-trips", base == str(MULTI) and abs(ts - 6.0) < 1e-6,
      f"{base} @ {ts}")
check("plain path unaffected by round-trip",
      ps.split_virtual_path(r"D:\Photos\DSC_0001.NEF") == (r"D:\Photos\DSC_0001.NEF", None))

# dedup: a locked-off clip should collapse to one survivor
static_keepers = [r for r in static if not r["dup_of"]]
check("static clip collapses to 1 keeper", len(static_keepers) == 1,
      f"{len(static_keepers)} keepers of {len(static)}")
multi_keepers = [r for r in multi if not r["dup_of"]]
check("distinct segments survive dedup", len(multi_keepers) >= 5,
      f"{len(multi_keepers)} keepers of {len(multi)}")

# --- extraction --------------------------------------------------------------
print("\n=== full-resolution extraction ===")
extracted = [r for r in frames if r["extracted_path"]]
check("per-clip cap enforced",
      all(sum(1 for r in extracted if r["source_video"] == v) <= 3
          for v in {r["source_video"] for r in extracted}),
      f"{len(extracted)} extracted total")
check("extracted files exist on disk",
      all(Path(r["extracted_path"]).exists() for r in extracted))

for r in extracted:
    im = Image.open(r["extracted_path"])
    if im.size != (W, H):
        check("extracted stills are NATIVE resolution", False,
              f"{Path(r['extracted_path']).name} is {im.size}, want {(W, H)}")
        break
else:
    check("extracted stills are NATIVE resolution", True,
          f"all {len(extracted)} are {W}x{H} (scoring proxy was {ps.SCORING_SIZE}px)")

# color check proves the seek landed in the correct segment
print("  seek accuracy (color of extracted frame vs its segment):")
acc_ok = True
for r in sorted(extracted, key=lambda r: (r["source_video"], r["timestamp_s"])):
    if r["source_video"] != str(MULTI):
        continue
    ts = r["timestamp_s"]
    seg = int(ts // SEG)
    if abs(ts - seg * SEG) < 0.4 or seg >= len(SEGMENTS):
        continue  # too close to a cut to assert on
    im = Image.open(r["extracted_path"]).convert("RGB")
    px = np.asarray(im.resize((32, 18)))[2, 2]  # top-left corner = background
    want = np.array(EXPECTED_RGB[seg])
    dist = float(np.abs(px.astype(int) - want).max())
    good = dist < 40
    acc_ok &= good
    print(f"    t={ts:5.1f}s seg{seg}  got RGB{tuple(int(v) for v in px)} "
          f"want RGB{tuple(want)}  {'ok' if good else 'MISMATCH'}")
check("extracted frames come from the right timestamp", acc_ok)

# --- report ------------------------------------------------------------------
print("\n=== report ===")
h = (out / "report.html").read_text(encoding="utf-8")
check("video badge rendered", 'class="badge VIDEO' in h)
check("kind filter present", 'id="kind"' in h)
check("view button present on frames", 'data-view="1"' in h)
check("open-folder link present", ">open folder<" in h)
check("extracted-still link present", ">extracted still<" in h)
check("video frames get previews", 'data-preview="previews/' in h)
check("photo cards still render", 'data-kind="photo"' in h)
check("no unreplaced placeholders", "__CARDS__" not in h and "__STATS__" not in h)

import csv as _csv
with open(out / "report.csv", encoding="utf-8-sig") as fh:
    hdr = next(_csv.reader(fh))
check("csv exposes video columns",
      {"source_type", "timestamp_s", "extracted_path", "source_video"} <= set(hdr))

# --- resume + --no-video -----------------------------------------------------
print("\n=== flags ===")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    ps.main(["--root", str(TMP), "--video-every", str(EVERY)])
check("re-run rescans nothing", "0 to do" in buf.getvalue(),
      [l for l in buf.getvalue().splitlines() if "to do" in l][0].strip())

buf2 = io.StringIO()
with contextlib.redirect_stdout(buf2):
    ps.main(["--root", str(TMP), "--no-video", "--rescore", "--limit", "3"])
o = buf2.getvalue()
check("--no-video hides clips from the walk", "Found 3 images and 0 videos" in o,
      [l for l in o.splitlines() if "Found" in l][0].strip())

# --- when a sampled frame was actually shot ---------------------------------
print("\n=== dates out of the clips ===")
from datetime import datetime, timedelta                             # noqa: E402

check("the recording time is read off the container",
      ps.probe_video_created(MULTI) == CLIP_TAKEN, repr(ps.probe_video_created(MULTI)))
check("a clip with no such tag reports none, rather than guessing",
      ps.probe_video_created(STATIC) is None, repr(ps.probe_video_created(STATIC)))

_conn = sqlite3.connect(OUTDIR / "scores.sqlite3")
_conn.row_factory = sqlite3.Row
frames = list(_conn.execute(
    "SELECT filename, timestamp_s, taken_at FROM photos "
    "WHERE source_video=? ORDER BY timestamp_s", (str(MULTI),)))
check("every frame of the dated clip carries a date",
      frames and all(f["taken_at"] for f in frames),
      f"{sum(1 for f in frames if f['taken_at'])} of {len(frames)}")
# The whole point of adding the offset: two stills out of one clip must not
# share a timestamp, or sorting by date cannot separate them.
check("each frame is dated by where it sits in the clip",
      all(f["taken_at"] ==
          (datetime.strptime(CLIP_TAKEN, "%Y-%m-%d %H:%M:%S")
           + timedelta(seconds=f["timestamp_s"])).strftime("%Y-%m-%d %H:%M:%S")
          for f in frames),
      str([(round(f["timestamp_s"], 1), f["taken_at"]) for f in frames[:3]]))
check("so no two frames of one clip share a moment",
      len({f["taken_at"] for f in frames}) == len(frames))

undated = list(_conn.execute(
    "SELECT taken_at FROM photos WHERE source_video=?", (str(STATIC),)))
check("an unstamped clip leaves its frames undated rather than inventing one",
      undated and all(u["taken_at"] is None for u in undated),
      str([u["taken_at"] for u in undated[:3]]))
_conn.close()

# A date is only useful if it reaches the page.
print("\n--- and it reaches the reports ---")
_rep = (OUTDIR / "report.html").read_text(encoding="utf-8")
check("the local report prints the day",
      "July 4, 2019" in _rep)
check("and the time of day",
      re.search(r"18:2[0-9]", _rep) is not None)

# --- HEIC, HEIF, AVIF and iPhone Live Photos -------------------------------
print("\n=== HEIC, HEIF and AVIF stills, and Live Photo clips ===")
LIVE = SCRATCH / "ps_live"
LIVE_OUT = SCRATCH / "ps_live_out"
for d in (LIVE, LIVE_OUT):
    shutil.rmtree(d, ignore_errors=True)
LIVE.mkdir(parents=True)

def still(path, fmt, seed, date=None):
    a = np.random.default_rng(seed).integers(0, 255, (6, 9, 3), dtype=np.uint8)
    im = Image.fromarray(a).resize((900, 600), Image.BICUBIC)
    exif = im.getexif()
    if date:
        exif.get_ifd(0x8769)[36867] = date
    im.save(path, fmt, quality=90, exif=exif)

def clip(path, seconds, color):
    ff(["-f", "lavfi", "-i", f"color=c={color}:s=960x720:r=25:d={seconds}",
        "-vf", "drawbox=x=100:y=100:w=200:h=200:color=white@1:t=fill",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)])

check("pillow-heif is installed, as requirements.txt asks", ps.HEIF_SUPPORT)
check("Pillow reads AVIF", ps.AVIF_SUPPORT)
still(LIVE / "IMG_0001.HEIC", "HEIF", 11, "2024:05:01 07:15:00")
still(LIVE / "CANON_0002.HIF", "HEIF", 12)
still(LIVE / "SONY_0003.heif", "HEIF", 13)
still(LIVE / "PHONE_0004.avif", "AVIF", 14)
still(LIVE / "IMG_0005.JPG", "JPEG", 15)
clip(LIVE / "IMG_0001.MOV", 3, "0x806040")     # a Live Photo: skipped
clip(LIVE / "IMG_0005.MOV", 8, "0x406080")     # same name, but a real clip
clip(LIVE / "IMG_0006.MOV", 3, "0x608040")     # short, but no photograph beside it

probes = []
_real_probe = ps.probe_duration
def counting_probe(p):
    probes.append(p)
    return _real_probe(p)
ps.probe_duration = counting_probe

_buf = io.StringIO()
with contextlib.redirect_stdout(_buf):
    rc = ps.main(["--root", str(LIVE), "--out", str(LIVE_OUT), "--no-calibrate"])
check("the run completes", rc == 0, _buf.getvalue()[-300:] if rc else "")
_db = sqlite3.connect(LIVE_OUT / "scores.sqlite3"); _db.row_factory = sqlite3.Row
_rows = _db.execute("SELECT * FROM photos").fetchall()
_photos = {r["filename"]: r for r in _rows if r["source_type"] == "photo"}
_clips = {Path(r["source_video"]).name for r in _rows if r["source_type"] == "video_frame"}
for name in ("IMG_0001.HEIC", "CANON_0002.HIF", "SONY_0003.heif", "PHONE_0004.avif"):
    r = _photos.get(name)
    check(f"{name} is scored without error",
          r is not None and r["error"] is None and r["width"] == 900,
          "" if r is None else str((r["error"], r["width"])))
check("a HEIC keeps its capture date",
      _photos.get("IMG_0001.HEIC") is not None
      and _photos["IMG_0001.HEIC"]["taken_at"] == "2024-05-01 07:15:00",
      "" if "IMG_0001.HEIC" not in _photos else str(_photos["IMG_0001.HEIC"]["taken_at"]))
check("a HEIC gets a JPEG preview a browser can show",
      any(p.suffix == ".jpg" for p in (LIVE_OUT / "previews").rglob("*")))
check("the Live Photo clip is skipped", "IMG_0001.MOV" not in _clips, str(sorted(_clips)))
check("and says so", "Skipped 1 Live Photo clips" in _buf.getvalue())
check("a longer clip sharing a photograph's name is still scored", "IMG_0005.MOV" in _clips)
check("a short clip with no photograph beside it is still scored", "IMG_0006.MOV" in _clips)
_db.close()

probes.clear()
with contextlib.redirect_stdout(io.StringIO()) as _buf2:
    ps.main(["--root", str(LIVE), "--out", str(LIVE_OUT), "--report-only"])
    ps.main(["--root", str(LIVE), "--out", str(LIVE_OUT), "--no-calibrate"])
check("a second run skips it again without measuring it again",
      "Skipped 1 Live Photo clips" in _buf2.getvalue() and probes == [],
      str([p.name for p in probes]))

ps.LIVE_PHOTO_MAX_SECONDS = 0
with contextlib.redirect_stdout(io.StringIO()):
    ps.main(["--root", str(LIVE), "--out", str(LIVE_OUT), "--no-calibrate"])
_db = sqlite3.connect(LIVE_OUT / "scores.sqlite3")
check("LIVE_PHOTO_MAX_SECONDS = 0 scores the clip after all",
      _db.execute("SELECT COUNT(*) FROM photos WHERE source_video LIKE ?",
                  ("%IMG_0001.MOV",)).fetchone()[0] > 0)
_db.close()
ps.probe_duration = _real_probe

_heif, _avif = ps.HEIF_SUPPORT, ps.AVIF_SUPPORT
ps.HEIF_SUPPORT = ps.AVIF_SUPPORT = False
shutil.rmtree(LIVE_OUT)
with contextlib.redirect_stdout(io.StringIO()) as _buf3:
    ps.main(["--root", str(LIVE), "--out", str(LIVE_OUT), "--no-calibrate", "--no-video"])
_db = sqlite3.connect(LIVE_OUT / "scores.sqlite3")
_n = _db.execute("SELECT COUNT(*) FROM photos").fetchone()[0]
_db.close()
check("without a reader, HEIF and AVIF are skipped with one message, not listed as errors",
      "Skipped 4 HEIC, HEIF or AVIF images" in _buf3.getvalue() and _n == 1,
      f"{_n} rows")
ps.HEIF_SUPPORT, ps.AVIF_SUPPORT = _heif, _avif
shutil.rmtree(LIVE, ignore_errors=True)
shutil.rmtree(LIVE_OUT, ignore_errors=True)

print("\n=== clips that share a name, change, or have an awkward one ===")
L2, O2 = SCRATCH / "vid2", SCRATCH / "vid2_out"
for d in (L2, O2):
    shutil.rmtree(d, ignore_errors=True)
def clip(path, color, seconds=1, x=100):
    path.parent.mkdir(parents=True, exist_ok=True)
    ff(["-f", "lavfi", "-i", f"color=c={color}:s={W}x{H}:r=25:d={seconds}",
        "-vf", f"drawbox=x={x}:y=100:w=300:h=300:color=white@1:t=fill",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)])
A, B2 = L2 / "Card A" / "MVI_0001.MP4", L2 / "Card B" / "MVI_0001.MP4"
clip(A, "0xE02020"); clip(B2, "0x2040E0", x=800)
PCT = L2 / "Card C" / "take %03d.MP4"
clip(PCT, "0x20C020", x=450)
def run2():
    b = io.StringIO()
    with contextlib.redirect_stdout(b):
        ps.main(["--root", str(L2), "--out", str(O2), "--no-calibrate"])
    c = sqlite3.connect(O2 / "scores.sqlite3"); c.row_factory = sqlite3.Row
    rows = c.execute("SELECT * FROM photos").fetchall(); c.close()
    return b.getvalue(), rows
def middle(row):
    with Image.open(row["extracted_path"]) as im:
        return im.convert("RGB").getpixel((W - 5, H - 5))
log2, rows2 = run2()
# The frame each clip's still was taken from. A clip can have more than one
# frame, and only the best of each near-identical set gets a still.
by = {r["source_video"]: r for r in sorted(rows2, key=lambda r: bool(r["extracted_path"]))}
_seen = str([(Path(r["source_video"]).parent.name, r["timestamp_s"], bool(r["extracted_path"]),
              (r["error"] or "")[:160]) for r in rows2]) + " " + " | ".join(l.strip() for l in log2.splitlines()
                                                 if "extract" in l.lower())
check("same-named clips each get their own still",
      by[str(A)]["extracted_path"] and by[str(B2)]["extracted_path"]
      and by[str(A)]["extracted_path"] != by[str(B2)]["extracted_path"], _seen)
if not (by[str(A)]["extracted_path"] and by[str(B2)]["extracted_path"]):
    print("\nSOME CHECKS FAILED")
    sys.exit(1)
check("showing its own clip", middle(by[str(A)])[0] > 180 and middle(by[str(B2)])[2] > 180,
      f"{middle(by[str(A)])} {middle(by[str(B2)])}")
check("a clip with % in its name gets a still",
      by[str(PCT)]["extracted_path"] and Path(by[str(PCT)]["extracted_path"]).exists())
# Newer ffmpeg can emit one more frame as a short clip ends, numbered one
# interval later, after the clip is over. Pretend to be that ffmpeg.
_real_run = subprocess.run
def _extra_frame_run(cmd, *a, **kw):
    r = _real_run(cmd, *a, **kw)
    cwd = kw.get("cwd")
    if cwd and any(str(c).startswith("fps=") for c in cmd):
        got = sorted(Path(cwd).glob("f_*.jpg"))
        for n in range(len(got) + 1, max(len(got), 1) + 2):
            Image.new("RGB", (64, 36), (200, 40, 40)).save(Path(cwd) / f"f_{n:05d}.jpg")
        # That ffmpeg wrote frames, so it finished without an error.
        return subprocess.CompletedProcess(cmd, 0, b"", b"")
    return r
subprocess.run = _extra_frame_run
try:
    _ff = ps.sample_video_frames(A, SCRATCH / "extra_frame")
finally:
    subprocess.run = _real_run
def _no_frames_run(cmd, *a, **kw):
    if any(str(c).startswith("fps=") for c in cmd):
        if kw.get("check"):
            raise subprocess.CalledProcessError(1, cmd, b"", b"Output file is empty")
        return subprocess.CompletedProcess(cmd, 1, b"", b"Output file is empty")
    return _real_run(cmd, *a, **kw)
subprocess.run = _no_frames_run
try:
    _short = ps.sample_video_frames(A, SCRATCH / "no_frames")
finally:
    subprocess.run = _real_run
check("a clip shorter than one interval still gets its midpoint when ffmpeg reports no frames",
      [round(t, 2) for t, _ in _short] == [0.5], str(_short))
check("a frame ffmpeg numbers after the end of the clip is dropped",
      _ff and all(t < 1.0 for t, _ in _ff), str([t for t, _ in _ff]))
log2, _ = run2()
check("nothing changed: nothing scored again", "0 to do" in log2)
clip(A, "0xE0D020", seconds=7)
log2, rows2 = run2()
mine = [r for r in rows2 if r["source_video"] == str(A)]
check("an edited clip is scored again, and only that one", "1 to do" in log2)
check("with only its new frames left", len(mine) > 1 and len({r["size"] for r in mine}) == 1
      and mine[0]["size"] == A.stat().st_size, str([r["timestamp_s"] for r in mine]))
check("and a still of the new version", all(middle(r)[1] > 150 for r in mine if r["extracted_path"])
      and any(r["extracted_path"] for r in mine))

print("\n" + ("ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED"))
sys.exit(0 if ok else 1)

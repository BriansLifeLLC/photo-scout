"""
Dry-run harness: exercises every part of photo_scout except the ML models,
which are stubbed. Generates synthetic images (including deliberate near-dupes
and a blurry frame) and checks that walk -> score -> cache -> dedup -> report works.
"""
import random, re, shutil, sys, sqlite3
from pathlib import Path
import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from _shared import check, finish         # noqa: E402
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("core")
import photo_scout as ps

TMP = SCRATCH / "ps_test"
if TMP.exists():
    shutil.rmtree(TMP)

random.seed(7); np.random.seed(7)

# the library is read-only, so output must live OUTSIDE the fixture
OUTDIR = SCRATCH / "ps_test_out"
shutil.rmtree(OUTDIR, ignore_errors=True)
ps.DEFAULT_OUT_DIR = OUTDIR

def synth(seed, size=(900, 600), blur=0):
    rng = np.random.default_rng(seed)
    # low-frequency color field + noise = something with real edge structure
    base = rng.integers(0, 255, (8, 12, 3), dtype=np.uint8)
    img = Image.fromarray(base).resize(size, Image.BICUBIC)
    noise = Image.fromarray(rng.integers(0, 90, (size[1], size[0], 3), dtype=np.uint8))
    img = Image.blend(img, noise, 0.35)
    if blur:
        img = img.filter(ImageFilter.GaussianBlur(blur))
    return img

# --- build a fake library: 2 folders, 1 nested subfolder ---------------------
layout = {
    "2011-06-28 - Wyoming": 6,
    "2011-06-28 - Wyoming/Old Faithful": 3,
    "2016-03-09 - Mustang and Mountains": 4,
}
made = []
for folder, n in layout.items():
    d = TMP / folder
    d.mkdir(parents=True, exist_ok=True)
    for i in range(n):
        p = d / f"DSC_{i:04d}.JPG"
        # The same photographs every time. They came from hash() once, which differs from
        # run to run, and about one set in fifty had near-duplicates too far apart to match.
        synth(len(made)).save(p, "JPEG", quality=92)
        made.append(p)

# deliberate near-duplicates: same content, different exposure + tiny crop
src = TMP / "2011-06-28 - Wyoming" / "DSC_0000.JPG"
base = Image.open(src)
for k, (bright, crop) in enumerate([(1.06, 0), (0.93, 4), (1.0, 8)], start=1):
    v = base.point(lambda x, b=bright: min(255, int(x * b)))
    if crop:
        v = v.crop((crop, crop, v.width - crop, v.height - crop)).resize(base.size)
    p = src.with_name(f"DSC_0000 ({k}).JPG")
    v.save(p, "JPEG", quality=92)
    made.append(p)

# one deliberately blurry frame
blurry = TMP / "2016-03-09 - Mustang and Mountains" / "DSC_9999.JPG"
synth(42, blur=9).save(blurry, "JPEG", quality=92)
made.append(blurry)

# a file inside a skipped dir - must NOT be picked up
skip = TMP / ".tmp.drivedownload"
skip.mkdir(exist_ok=True)
synth(1).save(skip / "junk.JPG", "JPEG")

# a non-image - must NOT be picked up
(TMP / "sync.ffs_db").write_text("not an image")

print(f"built {len(made)} real images + 2 decoys")

# --- stub the models ---------------------------------------------------------
class FakeScorer:
    def __init__(self, *a, **kw):
        self.rng = np.random.default_rng(1)
    def score(self, img, detail=None):
        # correlate fake aesthetic with actual sharpness so blur really lands low
        sharp = ps.sharpness_variance(img)
        aes = float(np.clip(4.2 + np.log1p(sharp) / 3.0 + self.rng.normal(0, .3), 3.5, 8.0))
        tier = self.rng.choice(["primary", "secondary", "distractor"], p=[.55, .25, .20])
        return {
            "laion_raw": aes,
            "musiq_raw": float(np.clip(4.4 + (aes - 5.5) * .4 + self.rng.normal(0, .2), 3.5, 6.5)),
            "subject_score": float({"primary": 88, "secondary": 62, "distractor": 18}[tier]
                                   + self.rng.normal(0, 5)),
            "subject_label": {"primary": ps.PRIMARY_PROMPTS[0][1],
                              "secondary": ps.SECONDARY_PROMPTS[0][1],
                              "distractor": ""}[tier],
            "subject_tier": tier,
        }
ps.Scorer = FakeScorer

# --- run it ------------------------------------------------------------------
rc = ps.main(["--root", str(TMP)])
assert rc == 0, f"exit code {rc}"

out = OUTDIR
db = sqlite3.connect(out / "scores.sqlite3"); db.row_factory = sqlite3.Row
rows = db.execute("SELECT * FROM photos").fetchall()

print("\n=== CHECKS ===")

check("scored exactly the real images", len(rows) == len(made), f"got {len(rows)}, want {len(made)}")
check("no errors", all(r["error"] is None for r in rows),
      str([r["error"] for r in rows if r["error"]][:2]))
check("skip-dir excluded", not any(".tmp.drivedownload" in r["path"] for r in rows))
check("non-image excluded", not any(r["filename"] == "sync.ffs_db" for r in rows))
check("nested subfolder walked", any("Old Faithful" in (r["folder"] or "") for r in rows))
check("every row has a note", all(r["note"] for r in rows))
check("every row has a verdict", all(r["verdict"] for r in rows))
check("composites in 0-100", all(0 <= r["composite"] <= 100 for r in rows))

dups = [r for r in rows if r["dup_of"]]
dup_group = {r["filename"] for r in dups}
check("near-dupes flagged", len(dups) == 3, f"got {len(dups)}: {sorted(dup_group)}")
check("dupes are the DSC_0000 family", all("DSC_0000" in f for f in dup_group))
# NB: each of the 3 folders has its own DSC_0000.JPG with different content,
# so scope this to the Wyoming folder where the dup family actually lives.
wy0 = [r for r in rows if r["folder"] == "2011-06-28 - Wyoming" and "DSC_0000" in r["filename"]]
check("dup family is 4 files", len(wy0) == 4, f"got {len(wy0)}")
check("exactly one keeper survives",
      sum(1 for r in wy0 if not r["dup_of"]) == 1,
      f"keepers: {[r['filename'] for r in wy0 if not r['dup_of']]}")
check("same-name files in other folders NOT merged",
      all(not r["dup_of"] for r in rows
          if r["filename"] == "DSC_0000.JPG" and r["folder"] != "2011-06-28 - Wyoming"))

br = next(r for r in rows if r["filename"] == "DSC_9999.JPG")
check("blurry frame detected", br["edge_width"] > ps.BLUR_STRONG
      and "looks soft or out of focus" in br["note"], f"{br['edge_width']:.2f}")
check("and no other frame is",
      all(r["edge_width"] <= ps.BLUR_SLIGHT for r in rows if r["filename"] != "DSC_9999.JPG"),
      str(sorted((round(r["edge_width"], 2) for r in rows), reverse=True)[:3]))
check("blurry frame penalised", "soft or out of focus" in br["note"])

# reports
html_p, csv_p, short_p = out / "report.html", out / "report.csv", out / "shortlist.csv"
check("report.html written", html_p.exists() and html_p.stat().st_size > 2000)
check("report.csv written", csv_p.exists())
check("shortlist.csv written", short_p.exists())
thumbs = list((out / "thumbs").glob("*.jpg"))
check("thumbnails generated", len(thumbs) == len(made), f"{len(thumbs)}/{len(made)}")

h = html_p.read_text(encoding="utf-8")
check("html retains file:/// hrefs as a no-JS fallback", "file:///" in h)
check("lightbox present", 'id="lb-img"' in h and 'data-view="1"' in h)
check("copy-path fallback present", "navigator.clipboard" in h)
check("no localhost helper", "127.0.0.1" not in h)
ncards = h.count('class="card')
check("html card count matches", ncards == len(made), f"{ncards} cards")
check("no unreplaced placeholders", "__CARDS__" not in h and "__STATS__" not in h)

# resume behavior: second run must score nothing new
import io, contextlib
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    ps.main(["--root", str(TMP)])
second = buf.getvalue()
check("resume skips already-scored", "0 to do" in second, second.splitlines()[1] if len(second.splitlines())>1 else "")

# --folder scoping
buf2 = io.StringIO()
with contextlib.redirect_stdout(buf2):
    ps.main(["--root", str(TMP), "--folder", "2016-03-09 - Mustang and Mountains", "--rescore"])
check("--folder scopes the walk", "Found 5 images and 0 videos" in buf2.getvalue(),
      str([l for l in buf2.getvalue().splitlines() if "Found" in l]))

# --- direct check of the scoring math, independent of the fake model ---------
print("\n=== compose() math ===")
def mk(aes, musiq, subj, tier, edge=0.5, hi=0.0, lo=0.0):
    r = ps.PhotoResult(path="x", rel_path="x", folder="f", filename="x.NEF", mtime=0, size=0,
                       laion_raw=aes, musiq_raw=musiq, subject_score=subj,
                       subject_tier=tier, subject_label=ps.PRIMARY_PROMPTS[0][1] if tier == "primary" else ps.SECONDARY_PROMPTS[0][1],
                       edge_width=edge, clip_hi=hi, clip_lo=lo)
    ps.compose(r)
    return r

# Derive the expectation from the configured weights rather than hardcoding a
# number, so retuning the weights can't silently invalidate this check.
_aes_pts = (7.0 - ps.AESTHETIC_RANGE_LAION[0]) / (ps.AESTHETIC_RANGE_LAION[1] - ps.AESTHETIC_RANGE_LAION[0]) * 100
_mus_pts = (5.4 - ps.AESTHETIC_RANGE_MUSIQ[0]) / (ps.AESTHETIC_RANGE_MUSIQ[1] - ps.AESTHETIC_RANGE_MUSIQ[0]) * 100
_expect = (ps.WEIGHT_AESTHETIC_LAION * _aes_pts + ps.WEIGHT_AESTHETIC_MUSIQ * _mus_pts
           + ps.WEIGHT_SUBJECT_CLIP * 92.0)
best = mk(7.0, 5.4, 92.0, "primary")
check("composite matches the weighted formula", abs(best.composite - _expect) < 0.05,
      f"got {best.composite:.2f}, expected {_expect:.2f} "
      f"({ps.WEIGHT_AESTHETIC_LAION}/{ps.WEIGHT_AESTHETIC_MUSIQ}/{ps.WEIGHT_SUBJECT_CLIP})")
check("weights total 1.0",
      abs(ps.WEIGHT_AESTHETIC_LAION + ps.WEIGHT_AESTHETIC_MUSIQ + ps.WEIGHT_SUBJECT_CLIP - 1.0) < 1e-9)
check("high scorer is TOP PICK", best.verdict == "TOP PICK", best.verdict)

worst = mk(4.1, 3.6, 12.0, "distractor")
check("weak image is LOW", worst.verdict == "LOW", f"{worst.composite:.1f}")

soft = mk(7.0, 5.4, 92.0, "primary", edge=1.5)
check("blur penalty applied", abs((best.composite - soft.composite) - ps.BLUR_PENALTY) < 0.01,
      f"{best.composite:.1f} -> {soft.composite:.1f}")
check("blur mentioned in note", "out of focus" in soft.note)

def blurred(edge, uneven, exposure=None, focal=None):
    r = mk(7.0, 5.4, 92.0, "primary", edge=edge)
    r.edge_uneven, r.exposure_s, r.focal_35mm = uneven, exposure, focal
    ps.compose(r)
    return r, best.composite - r.composite


r, lost = blurred(1.0, 1.1)
check("a little soft: the smaller penalty",
      abs(lost - ps.BLUR_SOFT_PENALTY) < 0.01 and r.note.endswith("may be slightly soft"), r.note)
r, lost = blurred(1.3, 1.6, 1 / 15, 200.0)
check("edges wider in one direction at a slow shutter: camera shake, with the settings shown",
      abs(lost - ps.MOTION_PENALTY) < 0.01
      and r.note.endswith("possible camera shake (1/15 s at 200 mm)"), r.note)
r, lost = blurred(1.3, 1.6, 1 / 4000, 200.0)
check("a very fast shutter rules shake out, not blur",
      r.note.endswith("looks soft or out of focus"), r.note)
r, lost = blurred(2.4, 1.6, 1 / 15, 200.0)
check("wide in every direction is out of focus, even if unevenly so",
      abs(lost - ps.BLUR_PENALTY) < 0.01 and r.note.endswith("looks soft or out of focus"), r.note)
r, lost = blurred(0.8, 2.0)
check("crisp edges are never motion, however uneven", lost == 0 and r.note == best.note, r.note)
for what, args, text in (
        ("soft", (1.5, 1.1), "looks soft or out of focus"),
        ("streaked", (1.3, 1.6), "possible motion blur"),
        ("a little soft", (1.0, 1.1), "may be slightly soft")):
    r, lost = blurred(*args, 20.0, 16.0)
    check(f"a long exposure that is {what} is noted but loses nothing",
          lost == 0 and r.note.endswith(f"{text} (20 s exposure)")
          and ps.split_note(r.note)[1] == f"{text} (20 s exposure)", r.note)
r, lost = blurred(1.5, 1.1, 0.9, 16.0)
check("just under a second still counts", abs(lost - ps.BLUR_PENALTY) < 0.01, r.note)
r = mk(7.0, 5.4, 92.0, "primary", hi=0.30)
r.exposure_s = 20.0
ps.compose(r)
check("a long exposure still loses points for blown highlights",
      best.composite - r.composite > 5 and r.note.endswith("highlights are blown"), r.note)

blown = mk(7.0, 5.4, 92.0, "primary", hi=0.30)
check("no edges to judge: never called soft",
      mk(7.0, 5.4, 92.0, "primary", edge=None).composite == best.composite)
check("highlight clipping penalised", blown.composite < best.composite)
check("clipping mentioned", "highlights are blown" in blown.note)

sec = mk(6.5, 5.5, 70.0, "secondary")
# The tier is what discounts the score; it is no longer spelled out in words on
# the card, where it was the same phrase on four cards in five.
check("secondary tier is recorded", sec.subject_tier == "secondary", sec.subject_tier)
check("and the note names the subject it matched",
      sec.note.split(ps.NOTE_SEP)[1].lower() == ps.SECONDARY_PROMPTS[0][1].lower(),
      sec.note)

print("\n--- a weak subject match is not named")
_named = ps.PRIMARY_PROMPTS[0][1].lower()
at, under = (mk(7.0, 5.4, s, "primary") for s in (ps.SUBJECT_LABEL_MIN, ps.SUBJECT_LABEL_MIN - 0.1))
check("at the cutoff the subject is named", _named in at.note.lower(), at.note)
check("just under it, the card says so instead",
      under.note.split(ps.NOTE_SEP)[1] == "No clear subject", under.note)
check("and the score only moves by the subject's own share",
      abs((at.composite - under.composite) - 0.1 * ps.WEIGHT_SUBJECT_CLIP) < 1e-6)
_labels = [l for table in (ps.PRIMARY_PROMPTS, ps.SECONDARY_PROMPTS, ps.DISTRACTOR_PROMPTS)
           for _, l in table]
check("every subject has its own label", len(_labels) == len(set(_labels)))

print("\n--- the feedback line is short and uniform")
for res in (best, worst, soft, blown, sec):
    parts = res.note.split(ps.NOTE_SEP)
    check(f"{res.verdict:8s} -> {res.note}",
          2 <= len(parts) <= 3
          and re.fullmatch(r"Aesthetic \d+", parts[0])
          and parts[1][0].isupper()
          and (len(parts) == 2 or parts[2] in ps.DEFECT_TEXTS))
check("nothing the card already shows is repeated",
      not any(g in res.note for res in (best, worst, soft, blown, sec)
              for g in ("TOP PICK", "LOW", "/100", "execution", "squarely")))

check("scores clamp at 100", mk(12.0, 9.0, 100.0, "primary").composite <= 100.0)
check("scores clamp at 0", mk(0.0, 0.0, 0.0, "distractor", edge=1.5).composite >= 0.0)
_laion = (6.5 - ps.AESTHETIC_RANGE_LAION[0]) / (ps.AESTHETIC_RANGE_LAION[1] - ps.AESTHETIC_RANGE_LAION[0]) * 100
check("without MUSIQ, LAION carries the aesthetic share",
      abs(mk(6.5, None, 80.0, "primary").composite
          - ((1 - ps.WEIGHT_SUBJECT_CLIP) * _laion + ps.WEIGHT_SUBJECT_CLIP * 80.0)) < 0.05)

# monotonicity: better aesthetic must never lower the composite
seq = [mk(a, 5.0, 70.0, "primary").composite for a in (4.5, 5.0, 5.5, 6.0, 6.5, 7.0)]
check("composite monotonic in aesthetic", all(b >= a for a, b in zip(seq, seq[1:])),
      str([round(s, 1) for s in seq]))

print("\n--- the aesthetic floors: a photograph is held only when both models miss")
_names = ("TOP_PICK_MIN_AESTHETIC_LAION", "STRONG_MIN_AESTHETIC_LAION",
          "TOP_PICK_MIN_AESTHETIC_MUSIQ", "STRONG_MIN_AESTHETIC_MUSIQ")
_floors = {n: getattr(ps, n) for n in _names}
_bands = ps.VERDICT_BANDS


def floors(laion_top, laion_strong, musiq_top, musiq_strong):
    for n, v in zip(_names, (laion_top, laion_strong, musiq_top, musiq_strong)):
        setattr(ps, n, v)


floors(5.4, 5.0, 5.25, 4.9)
# Bands low enough that the composite alone would make all of these TOP PICK.
ps.VERDICT_BANDS = [(1.0, "TOP PICK"), (0.5, "STRONG"), (0.2, "MAYBE"), (0.0, "LOW")]
above, between, below = mk(5.5, 4.5, 90.0, "primary"), mk(5.2, 4.5, 90.0, "primary"), \
    mk(4.8, 4.5, 90.0, "primary")
check("LAION above both its floors: the composite decides", above.verdict == "TOP PICK", above.verdict)
check("below both TOP PICK floors: held to STRONG", between.verdict == "STRONG", between.verdict)
check("below both STRONG floors too: held to MAYBE", below.verdict == "MAYBE", below.verdict)
for musiq, want in ((5.3, "TOP PICK"), (5.0, "STRONG")):
    r = mk(4.8, musiq, 90.0, "primary")
    check(f"LAION low but MUSIQ {musiq}: {want}", r.verdict == want, r.verdict)
r = mk(4.8, None, 90.0, "primary")
check("without a MUSIQ score, LAION's floor decides alone", r.verdict == "MAYBE", r.verdict)
check("the card's feedback line does not mention the floors",
      not any("floor" in r.note.lower() for r in (above, between, below)), between.note)
check("the composite itself is untouched", between.composite > 0 and below.composite >= 0
      and mk(5.2, 4.5, 90.0, "primary").composite == between.composite)
floors(5.4, 5.0, None, None)
r = mk(4.8, 5.3, 90.0, "primary")
check("MUSIQ's floors set to None: LAION decides alone", r.verdict == "MAYBE", r.verdict)
floors(None, None, None, None)
off = mk(4.8, 4.5, 90.0, "primary")
check("all None switches the floors off", off.verdict == "TOP PICK", off.verdict)
ps.VERDICT_BANDS = [(99.0, "TOP PICK"), (98.0, "STRONG"), (0.0, "MAYBE"), (-1.0, "LOW")]
floors(5.4, 5.0, 5.25, 4.9)
low = mk(4.8, 4.5, 90.0, "primary")
check("a floor never raises a verdict", low.verdict == "MAYBE", low.verdict)
floors(*(_floors[n] for n in _names))
ps.VERDICT_BANDS = _bands

# --- perceptual hash sanity --------------------------------------------------
print("\n=== phash ===")
a = synth(101); b = a.point(lambda x: min(255, int(x * 1.1))); c = synth(202)
ha, hb, hc = ps.perceptual_hash(a), ps.perceptual_hash(b), ps.perceptual_hash(c)
check("hash fits 64 bits", all(0 <= h < 2**64 for h in (ha, hb, hc)))
check("exposure shift stays near", ps.hamming64(ha, hb) <= ps.PHASH_HAMMING_THRESHOLD,
      f"distance {ps.hamming64(ha, hb)}")
check("different image is far", ps.hamming64(ha, hc) > ps.PHASH_HAMMING_THRESHOLD,
      f"distance {ps.hamming64(ha, hc)}")

# url helpers on a windows-style path
f = ps.win_folder_url(r"D:\Photos\2011-06-28 - Wyoming\DSC_0001.NEF")
check("folder url shape", f == "file:///D:/Photos/2011-06-28%20-%20Wyoming", f)

print("\nSample notes:")
for r in sorted(rows, key=lambda r: -r["composite"])[:3]:
    print(f"  [{r['verdict']:9s} {r['composite']:5.1f}] {r['filename']}: {r['note']}")
print(f"  [{br['verdict']:9s} {br['composite']:5.1f}] {br['filename']}: {br['note']}")

print("\n=== what the run ran on, and how long it took ===")
import contextlib, io, re, types  # noqa: E401,E402

check("durations read naturally",
      [ps.format_duration(x) for x in (0.44, 7.25, 18, 59.6, 61, 1014, 3600, 6411)]
      == ["0.4 s", "7.2 s", "18 s", "1 min 0 s", "1 min 1 s", "16 min 54 s",
          "1 h 0 min 0 s", "1 h 46 min 51 s"],
      [ps.format_duration(x) for x in (0.44, 7.25, 18, 59.6, 61, 1014, 3600, 6411)])
cpu = ps.describe_device("cpu")
check("a CPU run names the processor", cpu.startswith("CPU - ") and len(cpu) > 7
      and "(R)" not in cpu and "(TM)" not in cpu, cpu)
fake_torch = types.SimpleNamespace(cuda=types.SimpleNamespace(
    current_device=lambda: 0, get_device_name=lambda i: f"NVIDIA Test Card {i}"))
real_torch = sys.modules.get("torch")
sys.modules["torch"] = fake_torch
check("a GPU run names the GPU", ps.describe_device("cuda") == "GPU - NVIDIA Test Card 0"
      and ps.describe_device("cuda:1") == "GPU - NVIDIA Test Card 1", ps.describe_device("cuda"))
if real_torch is not None:
    sys.modules["torch"] = real_torch
else:
    del sys.modules["torch"]

RUNLIB, RUNOUT = SCRATCH / "ps_run_lib", SCRATCH / "ps_run_out"
for d in (RUNLIB, RUNOUT):
    shutil.rmtree(d, ignore_errors=True)
(RUNLIB / "a").mkdir(parents=True)
for i in range(5):
    synth(1000 + i).save(RUNLIB / "a" / f"IMG_{i}.JPG", "JPEG", quality=90)


class DeviceScorer(FakeScorer):
    """The fake models, announcing a device the way the real ones do."""
    stop_after = None

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        ps.RUN.device = "GPU - NVIDIA Test Card"
        ps.log(f"Running on: {ps.RUN.device}")
        self.n = 0

    def score(self, img, detail=None):
        self.n += 1
        if self.stop_after and self.n > self.stop_after:
            raise KeyboardInterrupt
        return super().score(img)


ps.Scorer = DeviceScorer


def run(*extra):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = ps.main(["--root", str(RUNLIB), "--out", str(RUNOUT), "--no-calibrate", *extra])
    return rc, buf.getvalue()


def summary(log):
    return log[log.rfind("-" * 60, 0, log.rfind("-" * 60)):]


rc, log = run()
sm = summary(log)
check("the device is named at the start", "Running on: GPU - NVIDIA Test Card" in log.split("-" * 60)[0])
check("and again at the end, with the total",
      "Done. Running on: GPU - NVIDIA Test Card" in sm and "Total runtime:" in sm, sm)
check("with a line per stage that ran",
      all(x in sm for x in ("Scoring", "Duplicates", "Reports"))
      and re.search(r"Scoring\s+\S.*5 images, [\d.]+ per second", sm), sm)
check("and none for a stage that did not", "Calibration" not in sm and "Video stills" not in sm)
check("scoring is broken down by step, with the wait for the drive",
      all(x in sm for x in (ps.PART_READ, ps.PART_SAVE_IMAGES, ps.PART_MEASURE, "Everything else"))
      and re.search(r"Reading photos\s.*%\s+about .* waiting for the drive", sm), sm)
check("with no line for videos when there are none", ps.PART_VIDEO not in sm, sm)
shares = [int(n) for n in re.findall(r"(\d+)%", sm)]
check("and both halves add up to the whole: the run, and the work done several at a time",
      abs(sum(shares) - 200) <= len(shares), str(shares))

rc, log = run()
sm = summary(log)
check("nothing new to score: says no models were loaded, at the start and the end",
      "Running on: no models loaded - nothing new to score" in log
      and "Done. No models loaded - nothing new to score." in sm, sm)
check("and the summary shows the library check, not scoring",
      "Library check" in sm and "nothing new to score" in sm and "Scoring" not in sm, sm)
check("with no breakdown either", ps.PART_READ not in sm and "%" not in sm, sm)

rc, log = run("--report-only")
sm = summary(log)
check("--report-only: reports only",
      "Running on: no models loaded - reports only" in log
      and "Reports" in sm and "Duplicates" not in sm and "Library check" not in sm, sm)
rc, log = run("--calibrate")
check("--calibrate: refits and regrades, loading no models",
      "no models loaded - refitting the score curve" in log
      and "Calibration" in summary(log) and "Reports" in summary(log), summary(log))
check("too few for a curve: says so, and regrades on the default scale anyway",
      rc == 0 and "too few to fit a curve" in log
      and "The default scale stays in use." in log
      and "Regraded 5 photographs from their stored results" in log, log[-600:])
for old in ("--force", "--recompute", "--no-nima"):
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            rc = ps.main(["--root", str(RUNLIB), "--out", str(RUNOUT), old])
    except SystemExit as exc:
        rc = exc.code
    check(f"the old name {old} is gone", rc == 2)

DeviceScorer.stop_after = 2
buf = io.StringIO()
stopped = False
with contextlib.redirect_stdout(buf):
    try:
        ps.main(["--root", str(RUNLIB), "--out", str(RUNOUT), "--no-calibrate", "--rescore"])
    except KeyboardInterrupt:
        stopped = True
log = buf.getvalue()
check("Ctrl+C: the summary still prints, saying it stopped early",
      stopped and "Stopped early. Running on: GPU - NVIDIA Test Card" in log
      and "(stopped early)" in log and re.search(r"Scoring\s+\S.*2 images", log), log[-500:])
DeviceScorer.stop_after = None
ps.Scorer = FakeScorer
for d in (RUNLIB, RUNOUT):
    shutil.rmtree(d, ignore_errors=True)

print("\n=== the log file ===")
LLIB, LOUT = SCRATCH / "ps_log_lib", SCRATCH / "ps_log_out"
NAME = "\u65e5\u672c trip"                       # in no Western European encoding
(LLIB / NAME).mkdir(parents=True)
synth(50).save(LLIB / NAME / "IMG_1.JPG", "JPEG")


def logs():
    return sorted((LOUT / ps.LOG_DIR).glob("*.log"))


class BrokenScorer(FakeScorer):
    def score(self, img, detail=None):
        raise ValueError("a made-up failure")


ps.Scorer = BrokenScorer
# Output as Windows gives it to a program whose output goes to a file.
raw = io.BytesIO()
screen = io.TextIOWrapper(raw, encoding="cp1252", write_through=True)
with contextlib.redirect_stdout(screen):
    rc = ps.main(["--root", str(LLIB), "--folder", NAME, "--out", str(LOUT)])
shown = raw.getvalue().decode("cp1252")
saved = logs()[-1].read_text(encoding="utf-8") if logs() else ""
check("a name the output cannot show does not stop the run",
      rc == 0 and "\\u65e5\\u672c trip" in shown, shown[:300].encode("ascii", "replace"))
check("the log file has the name as it is", NAME in saved)
check("the log file has every line the screen had",
      len(shown.splitlines()) > 5
      and all(ln in saved.encode("cp1252", "backslashreplace").decode("cp1252")
              for ln in shown.splitlines()))
check("and an error in full, which the screen only sums up",
      "Traceback" in saved and "a made-up failure" in saved and "Traceback" not in shown)
check("and the options used", f"--out {LOUT}" in saved.splitlines()[0])


def crash(*a, **k):
    raise RuntimeError("stopped by a bug")


real_modes, ps.run_modes = ps.run_modes, crash
for old in logs():
    old.unlink()
try:
    with contextlib.redirect_stdout(io.StringIO()):
        ps.main(["--root", str(LLIB), "--out", str(LOUT)])
    raised = False
except RuntimeError:
    raised = True
ps.run_modes = real_modes
check("a crash is in the log file too, and still reaches the screen",
      raised and "stopped by a bug" in logs()[-1].read_text(encoding="utf-8"))
for i in range(30):
    (LOUT / ps.LOG_DIR / f"photo-scout-20200101-0000{i:02d}.log").write_text("old", encoding="utf-8")
with contextlib.redirect_stdout(io.StringIO()):
    ps.main(["--root", str(LLIB), "--out", str(LOUT), "--report-only"])
check("old logs are cleared, the newest kept",
      ps.LOGS_KEPT - 1 <= len(logs()) <= ps.LOGS_KEPT      # two runs in a second share one
      and "2020" not in logs()[-1].name, len(logs()))
(LOUT / ps.LOG_DIR).rename(LOUT / "set_aside")
(LOUT / ps.LOG_DIR).write_text("in the way", encoding="utf-8")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    rc = ps.main(["--root", str(LLIB), "--out", str(LOUT), "--report-only"])
check("a log that cannot be written does not stop the run",
      rc == 0 and "No log file for this run" in buf.getvalue(), buf.getvalue()[:300])
ps.Scorer = FakeScorer

print("\n=== the blur check: how wide the cleanest edges are ===")
def faults(im, **kw):
    """The blur note an image earns, from measurement to wording."""
    edge, uneven = ps.edge_widths(im)
    return ps.defects(edge, 0.0, 0.0, uneven, **kw)


SOFT = ["looks soft or out of focus"]
def scene(seed, size=(1600, 1067)):
    """Overlapping shapes: crisp edges in every direction, as a photograph has."""
    rng = np.random.default_rng(seed)
    img = Image.new("RGB", (size[0] * 2, size[1] * 2), (120, 140, 160))
    draw = ImageDraw.Draw(img)
    for _ in range(160):
        x, y = rng.integers(0, img.width), rng.integers(0, img.height)
        w, h = rng.integers(60, 500, 2)
        shape = draw.ellipse if rng.random() < 0.5 else draw.rectangle
        shape((x, y, x + w, y + h), fill=tuple(int(v) for v in rng.integers(20, 235, 3)))
    return img.resize(size, Image.LANCZOS)


tex = scene(7)
check("a sharp frame earns no blur note", faults(tex) == [], ps.edge_widths(tex))
check("the same frame defocused does", faults(tex.filter(ImageFilter.GaussianBlur(4))) == SOFT)
bokeh = tex.filter(ImageFilter.GaussianBlur(6))
bokeh.paste(tex.crop((600, 400, 1000, 700)), (600, 400))
check("a sharp subject against a soft background does not", faults(bokeh) == [],
      ps.edge_widths(bokeh))
dim = tex.point(lambda x: x // 4)
check("nor does a dark exposure of a sharp frame", faults(dim) == [], ps.edge_widths(dim))
dim = tex.filter(ImageFilter.GaussianBlur(4)).point(lambda x: x // 2)
check("a dark defocused one does", faults(dim) == SOFT, ps.edge_widths(dim))
flat = Image.new("RGB", (1600, 1067), (90, 130, 200))
check("a frame with no edges has nothing to judge",
      ps.edge_widths(flat) == (None, None) and faults(flat) == [])
check("nor has a tiny one", ps.edge_widths(tex.crop((0, 0, 20, 20))) == (None, None))
big = tex.resize((4000, 2667), Image.LANCZOS)
check("measured on the same canvas whatever the file's size",
      abs(ps.edge_widths(big)[0] - ps.edge_widths(tex)[0]) < 0.1)

hills = np.zeros((1067, 1600), np.float32)
ridge = 650 + 90 * np.sin(np.arange(1600) / 140) + 40 * np.sin(np.arange(1600) / 36)
hills[:] = np.linspace(170, 110, 1067)[:, None]
hills[np.arange(1067)[:, None] > ridge] = 12
hills = Image.fromarray(hills.astype(np.uint8)).convert("RGB").filter(ImageFilter.GaussianBlur(0.4))
check("a crisp silhouette under an empty sky earns no blur note", faults(hills) == [],
      ps.edge_widths(hills))
check("but one out of focus does", faults(hills.filter(ImageFilter.GaussianBlur(2))) == SOFT)
widths = [ps.edge_widths(hills.filter(ImageFilter.GaussianBlur(q)))[0] for q in (1, 2, 3)]
check("edge width comes out in pixels, about the blur that was applied",
      all(abs(w - q) < 0.5 for w, q in zip(widths, (1, 2, 3))), [round(w, 2) for w in widths])


def streak(img, axis, n=25):
    """Straight-line motion blur: the mean of n shifted copies along one axis."""
    a = np.asarray(img, np.float32)
    pad = [(0, 0)] * 3
    pad[axis] = (n // 2, n // 2)
    p = np.pad(a, pad, mode="edge")
    out = sum(np.take(p, range(i, i + a.shape[axis]), axis=axis) for i in range(n)) / n
    return Image.fromarray(np.round(out).astype(np.uint8))


for name, axis in (("sideways", 1), ("vertical", 0)):
    moved = streak(tex, axis)
    check(f"{name} motion blur is named for what it is",
          faults(moved) == ["possible motion blur"], ps.edge_widths(moved))
steps, ps.EDGE_MIN_STEPS = ps.EDGE_MIN_STEPS, ps.EDGE_MIN_STEPS[:1]
strong_only = ps.edge_widths(faint := streak(tex, 1).point(lambda x: 100 + x // 8))
ps.EDGE_MIN_STEPS = steps
check("where a streak leaves only faint edges, those are measured",
      strong_only[1] == 1.0 and faults(faint) == ["possible motion blur"],
      (strong_only, ps.edge_widths(faint)))

print("\n=== a RAW file whose built-in preview is too small to judge blur ===")


class FakeRaw:
    """Stands in for rawpy: a preview, and the sensor data behind it."""
    def __init__(self, preview, sensor):
        self.preview, self.sensor, self.decodes = preview, sensor, 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_thumb(self):
        b = io.BytesIO()
        self.preview.save(b, "JPEG", quality=95)
        return types.SimpleNamespace(format="jpeg", data=b.getvalue())

    def postprocess(self, **kw):
        self.decodes += 1
        if self.sensor is None:
            raise FakeRawError("unsupported")
        return np.asarray(self.sensor)


class FakeRawError(Exception):
    pass


def with_raw(raw):
    fake = types.SimpleNamespace(
        imread=lambda p: raw, ThumbFormat=types.SimpleNamespace(JPEG="jpeg", BITMAP="bitmap"),
        LibRawError=FakeRawError, LibRawNoThumbnailError=FakeRawError,
        LibRawUnsupportedThumbnailError=FakeRawError)
    real = sys.modules.get("rawpy")
    sys.modules["rawpy"] = fake
    try:
        return ps.load_image(Path("x.dng"), ps.PREVIEW_SIZE)
    finally:
        if real is None:
            del sys.modules["rawpy"]
        else:
            sys.modules["rawpy"] = real


mushy = tex.filter(ImageFilter.GaussianBlur(3))
sensor = tex.resize((2048, 1366), Image.LANCZOS)
mushy = mushy.resize((1024, 683), Image.LANCZOS)
small = FakeRaw(mushy, sensor)
img = with_raw(small)
check("the preview is still the picture that is scored and shown",
      img.size == (1024, 683) and small.decodes == 1, (img.size, small.decodes))


class PlainScorer:
    def score(self, img, detail=None):
        return {"laion_raw": 6.0, "musiq_raw": 5.0, "subject_score": 90.0,
                "subject_label": ps.PRIMARY_PROMPTS[0][1], "subject_tier": "primary"}


def raw_note(im):
    res = ps.PhotoResult(path="x.dng", rel_path="x.dng", folder="f", filename="x.dng", mtime=0, size=0)
    ps._score_one(im, res, PlainScorer(), SCRATCH, False, False)
    return res.note


check("but blur is judged on the sensor data", "soft" not in raw_note(img), raw_note(img))
broken = with_raw(FakeRaw(mushy, None))
check("if that cannot be decoded, the preview is judged instead",
      raw_note(broken).endswith("looks soft or out of focus"), raw_note(broken))
large = FakeRaw(sensor, sensor)
check("a full-size preview needs no decoding",
      with_raw(large).info["psc_blur"] is None and large.decodes == 0)

print("\n=== motion and camera settings, from the file to the report ===")
MLIB, MOUT = SCRATCH / "ps_motion_lib", SCRATCH / "ps_motion_out"
(MLIB / "a").mkdir(parents=True)


def shot(name, img, exposure=None, focal=None):
    """Saved as a camera would: shutter speed, and focal length in 35mm terms."""
    exif = img.getexif()
    sub = exif.get_ifd(0x8769)
    if exposure:
        sub[0x829A] = exposure
    if focal:
        sub[0xA405] = focal
    img.save(MLIB / "a" / name, "JPEG", quality=95, exif=exif)
    return MLIB / "a" / name


moved = streak(tex, 1)
shot("SHAKE.JPG", moved, 1 / 15, 200)
shot("STREAK.JPG", streak(scene(8), 0))
shot("STILL.JPG", scene(9), 1 / 500, 50)
shot("NOFOCAL.JPG", scene(10), 1 / 60)


class FixedScorer:
    """The same answer for every photograph, and no MUSIQ when told to skip it."""
    made = []

    def __init__(self, device=None, use_musiq=True, **kw):
        self.use_musiq = use_musiq
        FixedScorer.made.append(use_musiq)

    def score(self, img, detail=None):
        return {"laion_raw": 6.0, "musiq_raw": 5.0 if self.use_musiq else None,
                "subject_score": 90.0, "subject_label": ps.PRIMARY_PROMPTS[0][1],
                "subject_tier": "primary"}


def scored(*a):
    with contextlib.redirect_stdout(io.StringIO()):
        rc = ps.main(["--root", str(MLIB), "--out", str(MOUT), "--no-calibrate", *a])
    with contextlib.closing(sqlite3.connect(MOUT / "scores.sqlite3")) as con:
        con.row_factory = sqlite3.Row
        return rc, {r["filename"]: dict(r) for r in con.execute("SELECT * FROM photos")}


ps.Scorer = FixedScorer
rc, got = scored()
r = got["SHAKE.JPG"]
check("shutter speed and focal length are read from the file and stored",
      rc == 0 and abs(r["exposure_s"] - 1 / 15) < 1e-4 and r["focal_35mm"] == 200,
      f"{r['exposure_s']} / {r['focal_35mm']}")
check("either one missing is stored as missing",
      got["STREAK.JPG"]["exposure_s"] is None and got["STREAK.JPG"]["focal_35mm"] is None
      and abs(got["NOFOCAL.JPG"]["exposure_s"] - 1 / 60) < 1e-4
      and got["NOFOCAL.JPG"]["focal_35mm"] is None)
direct = ps.edge_widths(Image.open(MLIB / "a" / "SHAKE.JPG").convert("RGB"))
check("blur is measured at full BLUR_SIZE, and both numbers reach the database",
      abs(r["edge_width"] - direct[0]) < 1e-6 and abs(r["edge_uneven"] - direct[1]) < 1e-6,
      (direct, r["edge_width"], r["edge_uneven"]))
check("the edge measures are stored, uneven for motion and not without",
      all(got[n]["edge_width"] > ps.BLUR_SLIGHT and got[n]["edge_uneven"] > ps.MOTION_UNEVEN
          for n in ("SHAKE.JPG", "STREAK.JPG"))
      and 0 < got["STILL.JPG"]["edge_width"] < ps.BLUR_SLIGHT,
      {k: (v["edge_width"], v["edge_uneven"]) for k, v in got.items()})
report = (MOUT / "report.html").read_text(encoding="utf-8")
check("so the card names camera shake, with the settings",
      r["note"].endswith("possible camera shake (1/15 s at 200 mm)")
      and "possible camera shake (1/15 s at 200 mm)" in report, r["note"])
check("and motion blur where the settings are unknown",
      got["STREAK.JPG"]["note"].endswith("possible motion blur"), got["STREAK.JPG"]["note"])

print("\n=== --no-musiq ===")
check("MUSIQ is used by default", FixedScorer.made == [True]
      and got["STILL.JPG"]["musiq_raw"] == 5.0)
rc, got = scored("--no-musiq", "--rescore")
r = got["STILL.JPG"]
lo, hi = ps.AESTHETIC_RANGE_LAION
want = ((ps.WEIGHT_AESTHETIC_LAION + ps.WEIGHT_AESTHETIC_MUSIQ) * (6.0 - lo) / (hi - lo) * 100
        + ps.WEIGHT_SUBJECT_CLIP * 90.0)
check("--no-musiq: never loaded, and nothing stored for it",
      rc == 0 and FixedScorer.made == [True, False] and r["musiq_raw"] is None)
check("LAION carries its share of the score", abs(r["composite"] - want) < 0.05,
      f"{r['composite']:.2f}, expected {want:.2f}")

finish()

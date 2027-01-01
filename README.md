# Photo Scout

[![Status: Public Beta](https://img.shields.io/badge/status-public%20beta-orange)](https://github.com/BriansLifeLLC/photo-scout/releases)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

<p align="center">
  <a href="docs/images/screenshot-01.png"><img src="docs/images/screenshot-01.png" width="49%" alt="The All photos view of a report: top picks, each card showing its rating, score, file name, folder, capture date and resolution, the reasons behind its score, tags and a heart button"></a>
  <a href="docs/images/screenshot-02.png"><img src="docs/images/screenshot-02.png" width="49%" alt="The Folders view of a report: one tile per folder, each a mosaic of its best photographs with the folder name, photo count, year and hearts"></a>
</p>

Photo Scout is an AI-powered photo **and video** analysis system that processes
entirely on your own machine.

Photo Scout creates a photo gallery of your highest-rated stills, based on
*aesthetics, focus and exposure, and configurable subject matter* preferences
(for example: desert or night sky). It's intended as a quality and subject
assessment and scoring application for a large photo or video library to
quickly narrow down top-rated stills.

Set it to process a library of photos and video and return to an organized
gallery of your highest-scored media. It's resumable; halt with Ctrl+C and
repeat the previous command when ready to pick up where you left off.

The report can also be uploaded as a photo gallery to any [Ghost CMS](https://ghost.org)
implementation that permits API access, and optionally features a
deployable "Heart" service to view and track visitors' most-liked photos.

I hope it's a functional and fun utility for your personal or professional
media collection.

Brian Salisbury\
Project Architect

**Photo Scout is in public beta:** features and options are still evolving. Please
report problems as [GitHub issues](https://github.com/BriansLifeLLC/photo-scout/issues).

### Paths in this document

Examples use POSIX paths. On Windows, write them the Windows way:

```
/path/to/photos      ->  "D:\Photos"
./photo-scout        ->  "C:\Users\you\photo-scout"
```

Quote any path containing spaces, on every platform.

### Contents

| | |
|---|---|
| [1. What AI does Photo Scout use?](#1-what-ai-does-photo-scout-use) | the models behind the scores |
| [2. What it actually measures](#2-what-it-actually-measures) | the models and checks behind a score |
| [3. The other things the script handles](#3-the-other-things-the-script-handles) | RAW, dedup, resume, the size floor |
| [4. Install](#4-install) | quick start; every step is in [INSTALL.md](INSTALL.md) |
| [5. Use](#5-use) | commands and options |
| [6. Output](#6-output) | the report and what else it writes |
| [7. Honest limitations](#7-honest-limitations) | what this cannot do |
| [8. Calibrating to your own library](#8-calibrating-to-your-own-library) | why scores need fitting |
| [9. Video](#9-video) | clips in the same pass |
| [10. Tagging](#10-tagging) | labeling in the browser |
| [11. Hiding photographs](#11-hiding-photographs) | keeping work out of reports |
| [12. Publishing to the web](#12-publishing-to-the-web) | the optional Ghost publisher |
| [13. Troubleshooting](#13-troubleshooting) | errors whose cause is far from the symptom |
| [14. License](#14-license) | MIT |
| [15. Contributing](#15-contributing) | tests, style, how to help |
| [16. References](#16-references) | the research behind the models and checks |

---

## 1. What AI does Photo Scout use?

Photo Scout actually understands what is in the photograph. It scores with **three neural networks**:

| Component | Technology | AI/ML? | Purpose |
|---|---|---|---|
| **Aesthetic** | [LAION-Aesthetic V2](https://laion.ai/blog/laion-aesthetics/)<sup>[[1]](#ref-1)</sup> + [CLIP ViT-L/14](https://openai.com/index/clip/)<sup>[[2]](#ref-2)</sup> | **Yes** | Estimates how appealing the photograph is |
| **Aesthetic** | [MUSIQ](https://research.google/blog/musiq-assessing-image-aesthetic-and-technical-quality-with-multi-scale-transformers/) (Google Research)<sup>[[3]](#ref-3)</sup>, trained on AVA<sup>[[4]](#ref-4)</sup> | **Yes** | Estimates how photographers would rate it |
| **Subject** | [CLIP ViT-L/14](https://openai.com/index/clip/)<sup>[[2]](#ref-2)</sup> | **Yes** | Determines how well the image matches desired subjects |
| Sharpness | How wide the cleanest edges are, by direction<sup>[[5]](#ref-5)</sup> | No | Detects missed focus, blur and much straight-line motion |
| Clipping | Pixel analysis | No | Detects blown highlights/crushed blacks |
| Deduplication | Perceptual hash<sup>[[6]](#ref-6)</sup> | No | Groups near-identical images |

Photo Scout uses **CLIP's image/text similarity capability**. It has configurable categories such as:

- red-rock canyons
- golden-hour peaks
- wide vistas
- desert terrain
- alpine lakes
- salt flats
- night sky
- storm light
- beaches and coastlines

It also has secondary categories such as architecture, wildlife, vehicles, events and crowds, botanical macro, black-and-white photography, abstract texture, etc., plus "distractor" categories such as documents, food, accidental frames and test shots.

So, for example, it can effectively distinguish:

> "This is a technically good photograph, but it isn't the type of photograph I'm looking for."

---

## 2. What it actually measures

There is no model that knows which of your photographs is the good one. What exists
are models that measure *components* of that judgment, and the script combines three
of them, then checks for faults they are soft on.

### Aesthetic (default weight 85%: LAION 40%, MUSIQ 45%)

**[LAION-Aesthetic V2](https://laion.ai/blog/laion-aesthetics/).**<sup>[[1]](#ref-1)</sup> A small neural network trained on hundreds of thousands of
human ratings of "how beautiful is this image." It sits on top of CLIP: CLIP turns
the photo into a 768-number summary of its content and style, and the aesthetic
head maps that summary to a score of roughly 1–10.

This is the closest thing to a proxy for "would someone hang this on a wall."

**[MUSIQ](https://research.google/blog/musiq-assessing-image-aesthetic-and-technical-quality-with-multi-scale-transformers/)** (Multi-scale Image Quality Transformer, from Google Research),<sup>[[3]](#ref-3)</sup> trained on
AVA:<sup>[[4]](#ref-4)</sup> a quarter of a million photographs rated by the members of a photography
contest site. Where LAION sees a 224px summary, MUSIQ reads the whole frame at
1024px, patch by patch, so composition and finish count as well as content.

The two were weighted against photographers' own picks — which frames from a shoot
were published, against the rest of the same shoot, across 55 shoots. Each did
about as well as the other alone, and better together. A technical-quality model
(NIMA,<sup>[[7]](#ref-7)</sup> KonIQ,<sup>[[8]](#ref-8)</sup> HyperIQA<sup>[[9]](#ref-9)</sup> and LIQE<sup>[[10]](#ref-10)</sup> were all tried) added nothing on curated work and
made portraits worse, so there isn't one; the checks below catch the faults instead.

### Quality checks

Measurements that catch faults the models are soft on:

- **Sharpness**: how many pixels the cleanest edges in the frame take to go from dark
  to light. Each edge is blurred by a known amount: a crisp one changes a lot, an
  already soft one hardly at all, and that gives its width.<sup>[[5]](#ref-5) [[11]](#ref-11) [[12]](#ref-12) [[13]](#ref-13)</sup> Only the cleanest edges
  count, so a sharp subject against a soft background reads as sharp, and so does a
  crisp ridgeline under an empty sky. A clearly soft photo takes a 10-point penalty
  and the report says so; a borderline one takes 5 points, as "may be slightly soft".
  A frame with almost no edges is not judged.
- **Motion**: straight-line blur widens the edges lying across the movement more than
  the rest, so edges are measured in four directions and the widest decides. When the
  directions differ enough, the note says "possible motion blur" and costs 5 points.
  When the camera recorded its shutter speed and 35mm-equivalent focal length, the
  note shows them, "possible camera shake (1/15 s at 200 mm)", and a shutter much
  faster than 1 / focal length rules motion out. A photo loses points for blur once
  at most.
- **Long exposures**: at one second or longer, blur is usually a choice: silky
  water, light trails, streaking clouds. It is still noted, with the exposure, but
  costs nothing. Shorter deliberate blur, such as panning, can't be told from an
  accident and loses points.
- **Clipping**: what fraction of pixels are pure white or pure black. Blown
  highlights are the single most common reason a landscape can't be printed large.

### Subject match (default weight 15%)

This is the part you tune to *your own subject matter*, and it's why the script does
something beyond generic aesthetic scoring.

CLIP can compare an image against a text description and say how well they match.<sup>[[2]](#ref-2)</sup>
The script defines three sets of descriptions:

- **Primary** — what you are actually trying to surface. The shipped list targets
  western landscape work: red rock canyons, golden-hour peaks, wide vistas, desert
  terrain, alpine lakes, salt flats, night sky, storm light, beaches and coastlines. **Replace these with
  descriptions of your own subject matter** — it is the single highest-leverage
  change you can make.
- **Secondary** — worth flagging when strong, but not the main target: architecture,
  environmental portraits, wildlife, botanical macro, nature detail, high-contrast
  black and white, abstract texture, roadside americana, vehicles, events and crowds.
  Discounted to 80% so the
  primary subject still floats to the top, while a genuinely strong outlier surfaces
  anyway.
- **Distractors** — things that should *not* surface: accidental frames, casual
  snapshots, test shots, underexposed frames, documents, food.

The subject score is how much of CLIP's confidence lands on target subjects versus
distractors. A gorgeous, technically perfect photo of a parking lot scores high on
aesthetics and gets pulled down here — which is correct.

**Why subject only carries 15%.** CLIP recognizes almost any competent example of
a target subject as on-subject, so on a focused library the subject score saturates —
on the library this was developed against, median 96.6 and 75th percentile 99.7. At a heavier weight it would add nearly the same constant to every
photograph — good at pushing snapshots and test frames down, useless at separating
one strong landscape from another. The weight sits on what actually varies.
Raise it toward 0.30 if your library is mixed enough that "is this even the right
subject?" is a live question — a general archive rather than a focused body of work.

The report also records *which* description matched, so you can filter for "show me
everything that read as desert terrain."

CLIP can only choose from the descriptions in the script, so a subject that isn't
listed gets the nearest one that is. When the distractors outweigh every subject (a
subject score under 50), that match is a weak guess, and the card says "No clear
subject" instead. This changes the wording, not the score. The cutoff is
`SUBJECT_LABEL_MIN`, and the CSV files keep the closest match either way.

### Composite

```
score = 0.40 x LAION + 0.45 x MUSIQ + 0.15 x subject
        - penalties for blur / blown highlights / crushed blacks
```

Without MUSIQ (`--no-musiq`, or if it cannot load), LAION carries the whole 85%.

**Resolution is not in that formula, on purpose.** See [Resolution is reported,
never scored](#resolution-is-reported-never-scored) below.

Then banded into `TOP PICK` (78+), `STRONG` (66+), `MAYBE` (54+), `LOW`.

**Those defaults are placeholders, and the script replaces them automatically.**
At the end of a scoring run it fits the scale to your own library (section 8).
Left uncalibrated they squash scores into the middle and starve the top band.

All weights, thresholds, band cutoffs, and prompt lists are constants in a single
CONFIGURATION block at the top of the script; nothing is baked in. After changing a
weight or a penalty, the next run redoes every score from the stored results in
seconds. Only changes to what the models actually see — the subject prompts,
`SCORING_SIZE` — need a full re-run with `--rescore`.

---

## 3. The other things the script handles

**RAW decoding, fast.** Nearly every RAW file contains a full-size JPEG preview that
the camera generated. The script extracts that instead of demosaicing the Bayer sensor data —
about 40x faster, and irrelevant to the outcome since everything gets resized to
512px for scoring anyway. It falls back to a half-resolution demosaic if a preview
is missing or too small. When the preview is under 1600px, as some editors leave
it, blur alone is judged on the demosaic, which makes those files slower. EXIF
orientation is applied so portrait shots aren't scored sideways.

**Near-duplicate collapsing.** Most libraries contain long runs — `DSC_0049` through
`DSC_0081`, bracketed and burst frames of one composition. The script computes a 64-bit perceptual hash (a "difference hash": resize to 9x8 grayscale,
emit one bit per horizontal brightness comparison),<sup>[[6]](#ref-6)</sup> groups anything within 5 bits of
another, and keeps only the highest-scoring frame as the group's representative.

The hash sees the broad pattern of light, not the subject, so two sunsets over
different lakes can match. To belong to a group, a photograph has to match the group's
best frame itself, and be from the same shoot: the same top-level folder. Frames of one
shoot taken within 10 minutes of each other may differ by up to 8 bits, because a burst
drifts. Photographs in different folders only count as duplicates when they were taken at
the same second, like an edited copy filed elsewhere, or, if either has no date, when
their hashes are identical.

This correctly handles `DSC_0631.NEF` / `DSC_0631 (2).NEF` pairs, which are common
after a card recovery or a careless import: different timestamps and file sizes mean
they may well be *different* photographs. Filename-based dedup would wrongly merge
them; content-based hashing decides on what the pixels actually show.

Duplicates are flagged, never deleted or hidden permanently — there's a checkbox in
the report to show them. If the frame standing for a group is deleted or hidden, the
next best one takes its place on the next run.

**Resume.** Every result is written to a SQLite database as it's computed, committed
every 25 images. Press Ctrl+C whenever; re-running the same command picks up where
it stopped and skips everything already scored. If you edit a photo, its
modification time changes and it gets re-scored automatically; so does an edited
video clip.

**One master report across all folders** — regenerated from the database every run,
so it always reflects everything scored so far.

**Supported formats.** The walker picks up these, and ignores everything else:

| | |
|---|---|
| RAW | `.nef` `.nrw` `.cr2` `.cr3` `.crw` `.arw` `.srf` `.sr2` `.raf` `.orf` `.rw2` `.pef` `.srw` `.rwl` `.3fr` `.fff` `.iiq` `.mrw` `.kdc` `.dcr` `.erf` `.mef` `.mos` `.dng` |
| Standard | `.jpg` `.jpeg` `.png` `.tif` `.tiff` `.webp` `.avif` |
| HEIF | `.heic` (iPhone), `.heif` and `.hif` (Canon, Sony, Fujifilm) |
| Video | `.mp4` `.mov` `.m4v` `.avi` `.mkv` `.mts` `.m2ts` `.wmv` `.mpg` `.mpeg` `.mxf` `.3gp` `.mod` `.tod` |

The lists are constants at the top of `photo_scout.py`; add an extension and it
is picked up on the next run. Files are read as these formats only, whatever their
name says: a PostScript file called `.jpg`, say, is reported as an error rather
than opened. `.psd` is deliberately absent — a layered
composite is finished work, not a candidate for triage.

**iPhone Live Photos are scored once.** A Live Photo is a photograph plus a
3-second `.mov` of the same name beside it. The photograph is scored and the
clip is skipped, since its frames would only be near-copies. Longer clips are
scored as usual, even when a photograph shares their name.
`LIVE_PHOTO_MAX_SECONDS = 0` scores Live Photo clips too.

**Video editors' cache folders are skipped.** Editing software keeps folders of
preview renders and cached media beside a project: temporary files the app recreates
whenever it needs them, usually copies of footage you already have, and sometimes in
formats ffmpeg cannot read. Photo Scout skips these folders and everything in them:

| Software | Folders |
|---|---|
| Adobe Premiere Pro | `Adobe Premiere Pro Preview Files`, `Adobe Premiere Pro Video Previews`, `Adobe Premiere Pro Audio Previews`, `Adobe Premiere Pro Auto-Save`, and any folder whose name ends in `.PRV` |
| Adobe apps generally | `Media Cache Files`, `Media Cache`, `Peak Files` |
| Adobe After Effects | `Adobe After Effects Disk Cache` |
| DaVinci Resolve | `CacheClip` |

Folder names are matched exactly, ignoring case, so an ordinary folder is never
caught by accident, and the run lists each one it skips. Anything scored from these
folders by an earlier run is left out of the reports too. The list is
`EDITOR_CACHE_DIRS` near the top of `photo_scout.py`.

### A practical size floor

**Images whose shorter side is under 500 pixels are not scored at all.** A real
library accumulates things that are not photographs: app icons, emoji, sprite
sheets, saved memes, reaction GIFs, downloaded web thumbnails. Scoring them wastes
time and puts junk in the report, and no aesthetic model will reliably tell you a
meme is not a landscape.

The test is dimensional rather than by file type, because a JPEG can be either:

```bash
python photo_scout.py --min-edge 800   # stricter
python photo_scout.py --min-edge 0     # score everything
```

- **The shorter side is what counts**, because it is the dimension that survives
  cropping. A genuine 3:1 panorama at 6000 × 2000 sails through; a 480 × 360 meme
  does not. Measuring the longer side would let most memes in.
- **500 sits in the empty gap between the two populations.** The smallest export
  any camera or phone produces is around 1024 on the long edge, so no real
  photograph comes near it.
- **Video is judged on the clip's own resolution**, since an extracted still comes
  out at native size. An SD clip is skipped whole.
- **RAW files are never checked.** Reading dimensions out of a NEF costs more than
  the check saves, and no camera has written one anywhere near the floor.
- The run prints how many it skipped and reminds you of `--min-edge 0`.

Change the floor and it takes effect on the next run, in both directions: raising it
drops those photographs from the database and the report, lowering it scores them
again. `MIN_IMAGE_EDGE` at the top of the script sets the default.

### Resolution is reported, never scored

This is the **only** place pixel count decides anything. Above the floor, how many
megapixels a file has never moves its score.

That takes deliberate work, because two of the measurements leak resolution if you
let them. MUSIQ is handed pixels directly and its output shifts with input size, so a
45 MP body would quietly out-score a 12 MP one on identical scenes. Sharpness
measures climb with pixel count, reporting "sharper" when they mean "bigger". So
every image is normalized to fixed canvases before anything measures it — longest
side 1600px for the sharpness check, 1024px for MUSIQ, 512px for CLIP, which resizes to
224 internally anyway.

The reasoning: resolution is a fact about the *file*, not a quality of the
*photograph*. Whether 2.1 MP is enough depends on the license you have in mind, and
that is your call, not a model's. So the dimensions are put in front of you instead —
on every card, in the lightbox, and as `width`, `height` and `megapixels` columns in
the CSV — while the models go on judging what they are actually good at: composition,
light, focus, exposure, subject.

**Hiding photographs you don't want scored or shown.** Name a folder
`hide_from_photo_scout` anywhere in the library and everything inside it — at any
depth — is left out. See §11 below.

---

## 4. Install

**[INSTALL.md](INSTALL.md) has every step**, for Windows, Debian and Ubuntu, and
macOS: installing Python, pip, Git and ffmpeg, choosing the right PyTorch build,
updating, and fixing an install that went wrong.

| | |
|---|---|
| Python | 3.11 or newer |
| Platforms | Linux, macOS, Windows. Every change is tested on Linux and Windows |
| GPU | Optional. NVIDIA CUDA is used when present; CPU works, but takes hours instead of minutes |
| Memory | 8 GB of RAM. Scoring uses about 3 GB, or 4 GB with 200-megapixel photographs |
| GPU memory | 4 GB or more (estimated). It doesn't depend on photograph size |
| Disk | ~2 GB for the models, plus the Python packages and ~300 KB per photograph |
| Network | First run only, to download the models |

With Python, Git and ffmpeg already installed, and somewhere outside your photo
library:

```bash
git clone https://github.com/BriansLifeLLC/photo-scout.git
cd photo-scout
python -m venv .venv             # Debian, Ubuntu, macOS: python3
source .venv/bin/activate        # Windows: .venv\Scripts\Activate.ps1

# NVIDIA card, driver 580 or newer. Older card or driver: cu126 instead of cu130.
# No NVIDIA card: see INSTALL.md
pip install torch --index-url https://download.pytorch.org/whl/cu130

pip install -r requirements.txt
```

---

## 5. Use

Run from the project directory with the virtual environment active. Output lands in
`_photo_scout/` beside the script; the library is only ever read.

Start with one folder, so you can sanity-check the results before committing to a
full run:

```bash
python photo_scout.py --root /path/to/photos --folder "2011-06-28 Yellowstone"
```

Open `_photo_scout/report.html`. Look at what it called a TOP PICK and
what it called LOW. If the balance is wrong, adjust the weights at the top of the
script and run `--calibrate`, or adjust the prompt lists and run `--rescore`.

When you're happy with the calibration, turn it loose on everything:

```bash
python photo_scout.py
```

Ctrl+C any time. The same command resumes.

**`--root` is only needed the first time.** The output folder remembers its library, so later
runs find it by themselves.

### One library for each output folder

An output folder holds one library. If you give it a different `--root`, the run stops, changes
nothing and tells you the options:

- **For a folder inside the library,** use `--folder`.
- **For a second library,** add `--out` with a folder of its own. Use the same `--out` whenever you
  work with that library, publishing included:

  ```bash
  python photo_scout.py --root /path/to/other/photos --out ./other_scout
  python photo_scout.py --out ./other_scout --report-only
  ```
- **To replace the library,** add `--reset`, which erases its scores and starts again.

This keeps photographs from one library from turning up in another's report or gallery.

Two libraries can be scored at the same time, each with its own `--out`, though one after the other
is about as fast. A second run on an output folder that is in use stops and changes nothing.

### Moving and renaming photographs

Reorganize whenever you like. A photograph keeps its scores, tags, **hide** tick and hearts.

- **Renamed or moved inside the library:** run Photo Scout again, without `--report-only`. It lists
  what it recognized, by size, modified date and the picture itself, and asks: `yes` keeps
  everything, `new` scores them as new photographs, and anything else stops.
- **The whole library moved:** give the new place once, with `--root /new/place`. New folders and
  renames on the way are fine. It asks first, and refuses if fewer than half of the photographs are
  there.

Stopping changes nothing. A scheduled run needs `--yes`, or it stops when it finds a rename.

Do this before publishing: until then, renamed photographs are left out of the gallery. A few can't be
recognized and count as new, so **hide them again if they were hidden**; see
[LIMITATIONS.md](LIMITATIONS.md).

**Keep `library.json`** in the output folder. It remembers what moved and gives each library its own
photograph IDs, so that two with the same file names don't share hearts on Ghost. To publish the
same library from a second computer, copy the file there before its first run.

### Options

| Flag | Effect |
|---|---|
| `--root DIR` | Your photo library. Needed the first time; after that the output folder remembers it |
| `--folder "NAME"` | Score only that subfolder — **scoping applies to scoring, not to the report** (see below) |
| `--limit 50` | Stop after 50 new images — good for a quick calibration pass |
| `--rescore` | Run the models on every photo again, even ones already scored (use after changing the prompts) |
| `--reset` | Delete all previous results and start over (see below) |
| `--yes` | Answer yes to every question: the `--reset` confirmation, and keeping the scores of photographs that were renamed or moved |
| `--workers 4` | How many photographs to read and measure at a time. Normally about one per processor core, up to 8. Lower it to use the computer during a run (see [Expected runtime](#expected-runtime)); the scores are the same |
| `--report-only` | Rebuild the reports from the database, score nothing |
| `--omit-hidden` | Leave the photographs you've hidden out of the report file altogether, for sharing (see section 11). The Ghost script leaves them out by default and has `--show-hidden` instead |
| `--strong-top` | Make a report of only the top picks and strong photographs, instead of the full one (see section 6) |
| `--view all` | Open the report on every photograph instead of the folder index |
| `--folder-outline "#b09468"` | Outline color of the folder tiles |
| `--out DIR` | Where everything is written, for one library (default `_photo_scout/` beside the script). Must not be inside the library, or contain it |
| `--calibrate` | Refit the score curve now, rather than when the library has next grown by 10%. Seconds, no models (normally automatic — see section 8) |
| `--no-calibrate` | Don't calibrate automatically after scoring |
| `--no-previews` | Skip the large JPEGs the lightbox displays (saves ~900 MB) |
| `--no-musiq` | Skip the MUSIQ model: faster on a CPU, LAION carries the aesthetic score alone |
| `--no-thumbs` | Skip contact-sheet thumbnails (smaller output, less useful report) |
| `--min-edge 800` | Raise the size floor (default 500px on the shorter side); `0` scores everything |
| `--no-dedup` | Don't group near-duplicates |
| `--no-video` | Stills only; ignore video files (see section 9) |
| `--video-every 1.5` | Sample video frames every 1.5s instead of 3.0 |
| `--no-extract` | Score video frames but don't export full-resolution stills |
| `--device cpu` | Force CPU |
| `--verbose` | Full tracebacks on screen when an image fails (the log file always has them) |

### Starting completely over

```bash
python photo_scout.py --reset
```

It prints what will go — how many scored results, thumbnails, previews and
extracted stills, and how many megabytes — then waits for you to type `yes`. Add
`--yes` to skip the prompt in a script. After deleting, it immediately begins a
fresh scoring run, so this one command is the whole clean-slate workflow.

Only the files and folders Photo Scout itself writes to the output directory are
removed; anything else in there stays, and the run lists it. The command refuses if
the output directory is inside the library or contains it, is a drive or home
folder, or doesn't hold `scores.sqlite3`. Your photographs and video are never
touched.

If another program has a file in the output folder open (`report.csv` in Excel, say),
Windows will not delete it: `--reset` says which file, and deletes nothing until you
close it.

A reset also discards `calibration.json`, but you don't need to do anything about
it — the run that follows re-fits the scale automatically.

**You usually don't need a full reset.** Cheaper options:

| Situation | Command |
|---|---|
| Changed a penalty or a floor | Nothing — the next run of any kind applies it |
| Changed weights, or the bands feel wrong | `--calibrate` (seconds, no models) |
| Changed the subject prompts or `SCORING_SIZE` | `--rescore` — re-scores, keeps the database |
| One folder needs redoing | `--rescore --folder "NAME"` |
| Genuinely want a clean slate | `--reset` |
| Moved the library | `--root /new/place` (keeps the scores) |
| Want a different library here | `--root /other/photos --reset` |

`--rescore` re-scores and overwrites in place, which is almost always what you want.
A true `--reset` is only needed to clear stale rows out of the database, for example after
deleting a lot of files. The report already leaves out anything no longer on disk.

### `--folder` scopes scoring, not the report

This trips people up. `--folder` controls **which photos get scored on this run**.
The report is always built from the *entire* database — one master report across the
whole library — so it will show folders you scored days ago alongside the one you
just processed. Those aren't new results; they're
history.

To review a single folder, open it from the index, or use the **folder dropdown** in
**All photos**. It lists every top-level folder with its image count, and picking one folds in that
folder's subfolders too — choosing a shoot folder also shows anything filed
underneath it. The header shows a live count of what's
currently visible, and the lightbox pages only through the filtered set.

Folder, verdict, photo/video and text filters all compose, so "TOP PICK in this one
folder" is two clicks.

### Expected runtime

About **15 minutes for 3,500 photographs**, measured with an RTX 3080 and an 8-core processor. Without
an NVIDIA card, allow **2–3 hours**.
Either way it is one-time, free, and resumable.

Photographs are read and measured several at a time, while the graphics card scores them one by one.
The summary at the end of a run shows where the time went. If **Waiting for photos** is a large share,
the processor or the drive is what holds the run back, not the graphics card.

**To use the computer during a run,** add `--workers 4`, or fewer. That leaves more of the processor
free, and may cost little or no time: on the computer above, 4 workers were as fast as 8. It doesn't
lighten the load on the graphics card.

---

## 6. Output

### A private workbench and a public window

Photo Scout makes two kinds of page, and they start from opposite ends on purpose.

**The local report is your workbench.** It lives on your computer and only you see it, so it
shows you everything: every rating from TOP PICK to LOW, the near-duplicates behind a checkbox,
and the photographs you've hidden behind a button. You can't judge what you can't see. Flags take
things away.

**The Ghost gallery is a public window.** Anyone might be looking, so it starts with the least:
your highest-rated photographs, one from each group of near-duplicates, and nothing you've hidden.
Flags add things, and forgetting one never puts more online than you meant to.

| | Local report | Ghost gallery |
|---|---|---|
| Ratings | All of them. `--strong-top` makes one of only TOP PICK and STRONG | Only TOP PICK and STRONG. `--all-photos` adds MAYBE and LOW, after asking |
| Near-duplicates | Behind a checkbox | Never |
| Photographs you ticked **hide** on | Behind the **Hidden** button. `--omit-hidden` leaves them out | Left out. `--show-hidden` puts them in, after asking |
| Photographs in a `hide_from_photo_scout` folder | Never | Never |

What you hide while working in the report is what stays off the gallery, once you've saved it:
see [Hiding photographs](#11-hiding-photographs).

### The files

Everything lands in `_photo_scout/` beside the script (override with `--out`):

- **`report.html`** — the master report. It opens on an index of your folders,
  each one a tile carrying a mosaic of its four best frames, its name, how many
  are inside and the year; click one to open it, **‹ All folders** to come back,
  and **All photos** for the flat contact sheet of everything. Whichever you
  choose is remembered. A card shows its thumbnail, verdict badge, score and
  one-sentence feedback; click a thumbnail to open it full-window in the
  lightbox. Filter buttons for TOP PICK / STRONG /
  MAYBE / LOW, a checkbox to reveal near-duplicates, and a search box for folder
  or filename. Under each thumbnail the folder takes one line and the capture date,
  time and pixel dimensions the next — dimensions because resolution is deliberately
  excluded from the score, so the judgment is yours, and on a separate line because
  a long folder name would otherwise crowd them off. Only the folder is ever
  shortened, with the full name on hover. All client-side — just double-click it.
- **`shortlist.csv`** — only the TOP PICK and STRONG keepers. This is the file to
  actually work from.
- **`report.csv`** — everything, all columns, for Excel or Lightroom import. A name
  that starts like a formula (`=`, `+`, `-`, `@`) gets a `'` in front, so that a
  spreadsheet shows it rather than running it.
- **`report_strong_top.html`** and **`.csv`** — only the top picks and strong
  photographs, when you run with `--strong-top`. The full report's files are left as
  they were. To make it from what is already scored, in seconds:
  `python photo_scout.py --report-only --strong-top`
- **`logs/`** — what each run printed, one file per run, with the full details of
  any error. The newest 20 are kept. They name your folders and files, so look
  one over before posting it in a bug report.
- **`scores.sqlite3`** — the resume database. Query it directly if you want.
- **`thumbs/`** — the 400px thumbnails in the report grid.
- **`previews/`** — the 1600px JPEGs the lightbox displays, rendered from the RAWs.
- **`extracted_stills/`** — full-resolution frames pulled out of video clips, one
  subfolder per clip. Only created if the library contains video (see section 9).
- **`calibration.json`** — the score scale fitted to this library. The file explains
  itself when you open it (see section 8). Written automatically and specific to
  your photographs, so it is not worth committing.
- **`tags.json`** — your tags. Hand-authored, so `--reset` preserves it. Git
  ignores it because it lists each photograph's full path; back it up by copying
  it elsewhere.
- **`library.json`** — what has been renamed, and what ties your photographs to their hearts
  and uploads on Ghost. `--reset` preserves it. Back it up with `tags.json`.

### On a phone or tablet

`report.html`, `report_strong_top.html` and the published Ghost page work the same way on a touchscreen:

- **The `−` and `+` buttons resize the grid.** Pinching zooms the whole page,
  which magnifies one column rather than showing more; these reflow it. Ten
  steps from 100px to 620px columns, remembered per page in the browser. A
  narrow screen starts two-up, and zooms out to three columns on a 390px phone —
  the gutter tightens below 600px, which is what makes the third column fit.
- **Swipe left or right in the lightbox** to move between photographs, or flick
  sideways with two fingers on a trackpad. Only a decisively sideways gesture
  counts — a mostly vertical one is someone scrolling — and one flick moves one
  photograph however much momentum it carries. In the local report both are off
  at 1:1, where dragging pans the photograph.
- **The toolbar stays at the top** as you scroll, so the filters, sort and search
  box stay reachable a thousand photographs down.
- **Form fields are 16px on touch devices.** Below that, iOS Safari zooms the
  whole page the moment one takes focus, and there is no way to opt out short of
  disabling pinch for every visitor.
- **The lightbox pins the page rather than hiding its overflow.** `overflow:
  hidden` is the obvious scroll lock and the wrong one on iOS: it does not
  reliably hold, and rotating the device with it set can leave the page zoomed in
  with nothing left to pan back.
- **Closing the lightbox leaves you on the photograph you were looking at**, not
  the one you originally tapped.
- On the published page, the lightbox has **its own heart** showing that
  photograph's tally. Liking from either place updates both, and the sort key
  behind "Most liked" with it.

### Folders, and why the report opens fast

The local report and the published gallery work the same way, and share the
same code for deciding what counts as one folder: only the top level, with any
date stripped off, so `2010-03-12 - Arches National Park` and its `Publish`
subfolder are one gallery called *Arches National Park*. Anything loose at the
top of the library collects under **Unfiled**, always last.

Click the folder name on any card to open that folder with everything in it: the search,
the tags picked in it, the rating and the photos/video choice are cleared. Near-duplicates
stay behind their checkbox, and **Visible** and **Hidden** stay as they were. **open folder** opens the real folder on
your computer instead.

The sort box serves both views and each keeps its own choice. The index has no
**Score** and no **File name**, a folder having neither of its own; inside a
folder there is no **Folder A–Z / Z–A**, every photograph in there sharing it.
The folder picker in the toolbar is put away in the folder view — the tiles are
the folders — and comes back in **All photos**, where it is the only way to
narrow to one. `--view all` builds a report that opens flat, and
`--folder-outline "#b09468"` changes the tile color; a color too dark to see
against the card is lifted, keeping its hue, until it clears the 3:1 contrast
floor a border needs to be visible at all.

Underneath, a card is not built until the folder holding it is opened. Every
card is still written by Python, but into a `<template>`, which a browser parses
and then leaves alone — no styles resolved, no layout. On a 4,234-photograph
library that is 642 elements at load instead of 91,472, and the report opens in
about a quarter of the time. Opening the largest folder in that library, 479
photographs, takes under half a second on a deliberately slowed machine. The
filters run on the data rather than on the grid, so a search from the index
still finds photographs in folders you have never opened.

### The lightbox

Click any thumbnail — or its **view** link — and the photo opens full-window in an
overlay. No server, no ports, nothing running in the background: just double-click
`report.html`.

Because a browser cannot decode a NEF, the overlay displays a 1600px JPEG that the
script renders from the RAW while scoring, stored in the output directory's `previews/`.

| Control | |
|---|---|
| click thumbnail, or **view** | open the lightbox |
| `←` `→` or the side arrows | previous / next photo |
| `P` or **▶ Play** | start or stop a slideshow from here |
| **8s** | seconds per photograph: each press steps 4 → 8 → 15 → 30 |
| `F` or **Full screen** | true full screen |
| `Z`, **1:1**, or click the image | toggle fit-to-window and actual pixels |
| `Esc`, **×**, or click the backdrop | close |
| **copy path** | the file's full path to the clipboard |
| **open folder** | the containing folder, as a `file:///` link |

Paging respects your current filter. Show only TOP PICK and the arrows walk just
those, so you can review a shortlist without the rest getting in the way. The next
and previous images preload, so paging is instant.

The counter in the top-left reads `4/57` — position within whatever is currently
filtered.

**The slideshow** is the same overlay on a clock. **▶ Play** — or `P` — advances
through whatever the arrows would have walked, in the order they would have
walked it, looping at the end. It moves on every eight seconds unless you choose
otherwise: the button beside Play shows the current pace and each press steps
it to 4, 8, 15 or 30 seconds — a quick pass over a shortlist at one end, a
screen left running at the other. Your choice is remembered in that browser, and
changing it mid-slideshow gives the photograph on screen the new interval from
that moment. It starts from the photograph you
opened rather than from the top, so where it begins is your choice. After a few
still seconds everything but the photograph fades out, including the cursor, and
the first movement, tap or keypress brings it all back; on a touchscreen the
first tap reveals the controls rather than closing the overlay. Pause and
everything stays put. Stepping by hand while it plays gives the new photograph a
full interval rather than the remainder of the last one, a backgrounded tab
holds its place instead of running through the folder unseen, and the screen is
kept awake while it runs. Photographs cross-fade unless the system has been
asked for reduced motion, in which case they cut.

**On opening the RAW itself:** the **open folder** link is a plain `file:///` link,
which in most browsers shows the folder's contents. Browsers deliberately refuse to
launch a desktop application from a link, so nothing in an HTML file can open a NEF
directly in your RAW editor — that boundary cannot be crossed from a web page. Use
**copy path** and paste it into your file manager when you want the real file.

Previews cost roughly 250 KB each — about 900 MB across 3,500 photographs. Lower
`PREVIEW_SIZE` to 1200 to roughly halve that, or pass `--no-previews` to skip them
(the report still works; the overlay will say there's nothing to show).

Under each thumbnail is one short line — the aesthetic score, LAION and MUSIQ
combined, and what the subject matcher saw:

> Aesthetic 81 · Golden-hour mountain peaks

If the photograph trips one of the quality checks, that is appended and colored,
since it is the only part of the line that is not on every card:

> Aesthetic 34 · A test shot · **looks soft or out of focus**

The verdict, the composite score and a video frame's timestamp are deliberately
absent: they are already on the card, in the badge, the number beside it and the
VIDEO chip. Restating them made every card read like every other one.

---

## 7. Honest limitations

Everything this tool cannot do, gets wrong, or does only approximately lives in
one place: **[LIMITATIONS.md](LIMITATIONS.md)**. Read it before you rely on the
output.

The two that matter most:

- **These are ranking tools, not judges.** LAION-Aesthetic reflects the average
  taste of its raters and under-rates subtle, minimalist and high-key work — in
  fine-art landscape, often the strongest work in the folder. Use the shortlist to cut
  thousands down to a few hundred worth your attention, then trust your own eye.
  Do not delete anything on the strength of a `LOW` rating.
- **The subject matcher only knows the prompts you give it.** If your own work
  keeps landing in the secondary tier, add prompts describing your actual
  photographs to `PRIMARY_PROMPTS`. This is the highest-leverage knob in the
  script, more so than the weights.

---

## 8. Calibrating to your own library

**This happens by itself.** At the end of any scoring run the script fits the
score scale to your library — you don't have to run anything. It loads no models
and takes seconds.

It re-fits when there's no calibration yet, or when the number of scored photos
has moved by more than 10% since the last fit. Small additions leave it alone;
scoring another 40 folders re-fits it. The log says which happened.

```bash
python photo_scout.py --calibrate      # force a re-fit now
python photo_scout.py --no-calibrate   # leave the defaults alone
```

Without a calibration, the fixed cutoffs in `VERDICT_BANDS` decide the verdicts.
Once the library is calibrated, `calibration.json` holds its own cutoffs and those
are used instead.

### Why it's needed

`AESTHETIC_RANGE_LAION` assumes LAION-Aesthetic values spread from 4.0 to 7.5.
On a real personal library they don't — a first run here produced a range of **3.88 to 6.03**,
with the median at 5.02. Because the top of the assumed range is never approached,
the best photograph in the folder mapped to about 58/100 instead of near 100, every
score got squashed into the middle, and nothing could reach TOP PICK no matter how
good it was.

`--calibrate` reads the raw model outputs already stored in the database, stretches
the observed 2nd–99th percentile across 0–100, and then sets the band cutoffs by
percentile of the result: **top 5% TOP PICK, next 15% STRONG, next 30% MAYBE,
bottom half LOW**. It writes `calibration.json` and every later run
honors it, so newly scored folders are judged on the same scale.

Change the proportions by editing `BAND_QUANTILES` in the script and re-running
`--calibrate`. Delete `calibration.json` to return to the defaults.

The file is generated, never hand-written, and describes one library — so it is
git-ignored rather than shipped.

Calibration **rescales, it does not reorder** — your best photograph is the same
photograph before and after. What changes is where the lines fall.

### Aesthetic floors

Calibration grades on a curve: the top 5% of a library are TOP PICK however good
that library is, so a weak batch scored on its own would still have its best
crowned. Floors on the raw aesthetic scores — each model's own rating, before any
calibration — make sure the top verdicts also mean a model rated the photograph
well. A photograph is held one verdict lower only when it misses **both** models'
floors, so LAION's blind spot for subtle, minimalist work can't veto a photograph
MUSIQ rates highly:

| Setting | Default | Below both LAION's and MUSIQ's floor, a photograph |
|---|---|---|
| `TOP_PICK_MIN_AESTHETIC_LAION` / `TOP_PICK_MIN_AESTHETIC_MUSIQ` | 5.4 / 5.25 | is held to STRONG |
| `STRONG_MIN_AESTHETIC_LAION` / `STRONG_MIN_AESTHETIC_MUSIQ` | 5.0 / 4.9 | is held to MAYBE |

For scale, a personal library typically centers around 5 on LAION and 4.5 on
MUSIQ, and LAION's own "good aesthetics" image sets start at 5, 6 and 6.5. The
MUSIQ floors are set to be as strict as LAION's. Raise a floor to make that
verdict stricter, lower it to relax it, or set it to `None` to leave that model
out (both `None` switches the floor off). Without MUSIQ, LAION's floor decides
alone. A change takes effect on the next run of any kind; nothing is rescored.

### Retuning without re-scoring

Every raw model output is stored, and every run — even `--report-only` — redoes the
score, verdict and card text from those stored results with the settings in the
script as they are now. It takes well under a second, so a change to the weights,
penalties, floors or `VERDICT_BANDS` simply applies the next time you run anything.
`photo_scout_ghost.py` grades the same way when it publishes.

After changing the weights, also refit the curve, since the new scores spread
differently:

```bash
python photo_scout.py --calibrate
```

With fewer than 30 scored photos there is too little to fit a curve, so it says so
and leaves the scale as it was. Only changes that affect what the *models see* — the
subject prompt lists, `SCORING_SIZE` — require a real re-run with `--rescore`.

### One thing calibration can't fix

`subject_score` saturates. In that first run its median was 96.6 and its 75th
percentile 99.7, because the CLIP softmax uses a sharp temperature that makes the
subject match nearly binary. For anything recognizably a landscape it pins near
100, so its share of the composite (then 30%) is close to a constant and contributes little
discrimination *between* your good photographs — though it still does real work
pushing snapshots and test frames down.

This is why `WEIGHT_SUBJECT_CLIP` ships at 0.15 rather than 0.30, with the difference
moved onto the aesthetic models.

If you want to compare, set `WEIGHT_SUBJECT_CLIP` back to 0.30, take the 0.15
from `WEIGHT_AESTHETIC_LAION` and `WEIGHT_AESTHETIC_MUSIQ`, and run `--calibrate`
— it's instant and reversible.

---

## 9. Video

Video is built into the script — not a separate command, not a separate pass. The
walker picks up `.mp4 .mov .m4v .avi .mkv .mts .m2ts .wmv .mpg .mpeg .mxf .3gp
.mod .tod` alongside the stills, and each clip is turned into sampled frames that are scored by exactly the
same three models. One command covers the whole library:

```bash
python photo_scout.py
```

`ffmpeg` is invoked as a subprocess from inside Python — you never type an ffmpeg
command yourself. If ffmpeg isn't on your PATH the script says so and processes
stills only, rather than failing.

[INSTALL.md](INSTALL.md) covers installing ffmpeg.

### How a clip becomes stills

1. **Sample.** One frame every 3 seconds is pulled out in a single decode pass,
   at most 1600px wide. These are throwaway scoring proxies.
2. **Score.** Each frame goes through the same scoring and checks as a
   photograph, minus a flat 6-point handicap (`VIDEO_FRAME_PENALTY`).
   Video frames are 8-bit, chroma-subsampled, inter-frame compressed, and often
   carry motion blur from a shutter angle chosen for motion rather than stills —
   they are genuinely weaker source material, and the handicap stops them crowding
   real photographs out of the shortlist.
3. **Dedup.** Frames go through the same perceptual-hash grouping as photos. A
   locked-off tripod shot collapses to its single best frame instead of forty
   copies of one composition. This is why the sampling interval can be generous.
4. **Extract.** *Surviving* frames scoring 66+ get re-extracted from the source
   clip at **full native resolution** as real PNG files, written to the output
   directory's `extracted_stills/`, in a folder per clip: its name plus a short
   code, since cameras reuse names. Capped at 12 per clip so one
   good sequence can't flood the output; the script logs it when the cap bites.

The seek for step 4 is two-stage — a fast keyframe jump to two seconds before the
target, then an accurate decode forward. Input-only seeking is fast but lands on
the wrong frame; output-only seeking is exact but decodes the clip from zero. The
hybrid is both.

### Video options

| Flag | Effect |
|---|---|
| `--no-video` | Stills only; ignore clips entirely |
| `--video-every 1.5` | Sample more densely (default 3.0 seconds) |
| `--no-extract` | Score frames but skip full-resolution export |

Tuning constants at the top of the script: `VIDEO_FRAME_PENALTY`,
`VIDEO_EXTRACT_MIN_SCORE`, `VIDEO_EXTRACT_MAX_PER_VIDEO`, `VIDEO_EXTRACT_FORMAT`
(`png` for lossless, `jpg` to save disk), `VIDEO_MAX_SAMPLES`.

### In the report

Video frames appear in the same master report as the photographs, with a purple
`VIDEO 1:23` badge and the timestamp. There's a dropdown to show photos only, video
frames only, or both. Each frame card links to **view**, **open folder**, and —
once extracted — **extracted still** in green, which opens that still's folder.

`report.csv` has `source_type`, `timestamp_s`, `source_video`, and
`extracted_path` columns, so you can sort a spreadsheet by score and see exactly
which clip and which second every candidate came from.

### The honest limitation

Resolution. A 1080p frame is 2.1 megapixels — fine for web and licensing, marginal
for a print much beyond 8x10. 4K gives you 8.3 MP, which prints respectably. Against
even a 12 MP RAW file, video frames start at a real disadvantage that no scoring can
fix. Treat extracted stills as a bonus tier rather than as peers of the photographs.

The score will not tell you this, deliberately: pixel count is reported beside every
frame and kept out of every score (see [Resolution is reported, never
scored](#resolution-is-reported-never-scored)). Clips too small to be worth
considering at all are dropped whole by the size floor, and you judge the rest.

Video frames do carry a flat 6-point handicap, but it stands for something else
entirely: 8-bit depth instead of 12 or 14, chroma subsampling, inter-frame
compression, and motion blur from a shutter angle chosen to make movement look
smooth rather than to freeze an instant. Those are real deficits the models cannot
see in a downscaled proxy. It is flat rather than proportional because the deficit
belongs to the medium, not to the individual frame — a great frame and a poor frame
off the same clip share a codec. Set `VIDEO_FRAME_PENALTY` to `0` if you disagree,
and the next run will redo every score in seconds.

Resumability works the same as for photos: a clip whose frames are already in the
database is skipped on re-runs unless the clip has changed, so you can Ctrl+C
mid-library and continue later.

### When a video still was shot

A clip records the moment it started, and Photo Scout reads it — one header
read per clip, nothing decoded — then adds each frame's own offset. So two
stills pulled from one long clip carry different times and sort apart, and a
video still sits among your photographs in date order rather than falling to
the bottom.

It shows up wherever a capture date does: the local report, the Ghost gallery,
the CSV, and the date sorts in both.

A clip that recorded no date stays undated rather than being given a guess, and
sinks to the bottom of a date sort like any undated photograph. A dead camera
clock — the 1904 and 1970 stamps some cameras write — is treated as no date at
all. The time is taken as the camera's clock read it and is **not** converted
between time zones, the same way an EXIF capture time is: shifting an evening
shoot to UTC would file it in the small hours of the next day.

---

## 10. Tagging

Every card has a text box under it. Type a word or phrase and press **Enter** or
type a **comma** to turn it into a tag. Multi-word tags like `Lake Photos` work.
Clicking away commits whatever you were typing, so a half-finished tag isn't lost.

Each tag gets its own color, derived from a hash of its text. The same tag is
therefore the same color on every card, in the search box, and between sessions.

Only letters, digits, spaces, underscores and hyphens survive; everything else is
stripped as you type. That keeps tags safe to render — with no angle brackets or
quotes there is nothing that can be injected into the page. The same rule is
enforced again in Python when reading `tags.json`, since that file is editable.

### Searching by tag

Click the search box and a dropdown lists every tag in use, with a count of how
many photographs carry it. Typing filters that list live. Click a tag, or use the
arrow keys and Enter, and it becomes a colored chip in the search box.

Multiple chips are **ORed** — a photo shows if it carries *any* of them. Picking
`Lake` and `Desert` gives you both sets, even when no single photograph has both
tags; each extra chip widens the results rather than narrowing them. Chips sort
alphabetically, each has an × to remove it, and Backspace in an empty search box
removes the last one. Free text still searches folder and filename as before, so
the box does both jobs.

### Where your tags are kept

Tags are personal. Each person adds their own, for their own searching and sorting, and
nobody else sees them. This is true of the local reports (`report.html` and
`report_strong_top.html`) and of a gallery published to Ghost: Photo Scout never sends tags
anywhere, and never builds them into a page. They do not affect scores or rankings.

**Tags save in your browser as you type.** Open the page again at the exact same URL,
in the same browser (Chrome, for example), and they are still there, even after a
rebuild or a `--reset`. A different browser or computer starts without them, and
clearing the browser's site data erases them. Each page has its own URL, so each keeps
its own tags. A gallery on Ghost keeps them when you rename its page there.

### Saving and loading tags

**Save tags** downloads a copy of the page's tags, usually to your Downloads folder. Use
it as a backup, to move tags to another browser, or to keep different sets: rename the
file and store it wherever you like.

**Load tags** opens a saved file. Its tags replace the ones on the page, after asking,
and **Undo** puts the earlier ones back. Photographs in the file that are not on the
page are skipped, and the message says how many.

A local report saves `tags.json` and a Ghost page saves `psc-web-tags.json`. A file from
one cannot be loaded into the other, because a published page does not know where your
photographs are stored.

### Tags in the CSV files (optional)

Photo Scout cannot see the tags in your browser. To have them in the `tags` column of
the CSV files, put `tags.json`, under exactly that name, in the output folder
(`_photo_scout/`) and run with `--report-only` (add `--strong-top` for the shortlist).
The only other thing the file does there is hide photographs — see
[Hiding from the report](#hiding-from-the-report). `--reset` does **not** delete or change it.

### A gallery without tags

Add `--no-tags` when publishing to Ghost to leave tagging out of the page: no tag box
under the photographs, no **Save tags** or **Load tags**, and no tags in the search box.

---

## 11. Hiding photographs

There are two ways to keep photographs out: tick **hide** on a card, or move them into a
folder with a special name. Ticking is quicker; the folder is safer.

| | **hide** box | `hide_from_photo_scout` folder |
|---|---|---|
| Good for | Tidying the gallery: weak or repetitive photographs | Anything truly private |
| Scored, with a thumbnail and preview made | Yes | No, never even opened, if it was there before the first scan |
| In the local report | Yes, with **Hidden** turned on | No |
| On a normal Ghost page | No | No |
| On a Ghost page made with [`--show-hidden`](#showing-hidden-photographs-on-ghost) | **Yes, and its image is uploaded** | No |
| Depends on | `tags.json` being saved, and Photo Scout recognizing the file if you move it | Only the folder's name |

**The local report and the Ghost page treat hidden photographs in opposite ways by default**,
because only you see one of them, and anyone might see the other:

| | Local report (`photo_scout.py`) | Ghost page (`photo_scout_ghost.py`) |
|---|---|---|
| By default | **Has them.** The report opens without them, and **Hidden** shows them | **Never has them.** No hide boxes and no buttons either |
| The flag that changes it | `--omit-hidden` leaves them out, for a report to share | `--show-hidden` puts them in, after asking |

Each flag belongs to its own script. Neither one affects a `hide_from_photo_scout` folder, whose
photographs are left out of both.

### Hiding from the report

Every card in the local reports has a small **hide** box beside **open folder**. Tick it
and the photograph disappears, along with its near-duplicates — otherwise the next best
frame of the same moment would only take its place. **Undo** in the message puts them back.

Once something is hidden, two buttons appear in the toolbar, **Visible** and **Hidden**, each
on or off by itself. A report opens with only **Visible** on. Turn on **Hidden** as well to see
hidden photographs among the rest, marked **HIDDEN**, or only **Hidden** to see just those,
near-duplicates included. They work the same in **All photos**, in the folder index and inside
a folder, and the folders' counts and covers follow them. Untick **hide** on a hidden
photograph to bring it and its near-duplicates back.

That much happens in your browser. To keep them out of the CSV files and off Ghost too:

1. Click **Save tags** and put `tags.json` in the output folder (`_photo_scout/`),
   replacing the one there.
2. Run with `--report-only` to rebuild the CSV files.
3. Publish as usual. Hidden photographs are left off the page, and the run says how many.
   Images uploaded earlier need clearing separately — see
   [Already published to Ghost?](#already-published-to-ghost).

They are saved as a list, `hidden_photos`, inside `tags.json`.

**To share a report without them**, add `--omit-hidden` to a run, such as
`--report-only --omit-hidden`. The hidden photographs are left out of the report file
altogether, not just out of sight, and so are the hide boxes and the two buttons. Only
photographs saved in `tags.json` count, so do step 1 first. It writes the same file, so run
again without it to get the boxes back. Their images stay in the `thumbs` and `previews`
folders: if you share the whole output folder, they go with it.

Photo Scout guards against hidden photographs coming back by accident:

- If something hidden last time no longer is, because `tags.json` or the near-duplicates
  have changed, the next run warns you,
  and publishing asks before including it. With nobody at the keyboard it stops, unless
  `--yes` is given. It remembers through `hidden_photos.json` in the output folder, which
  `--reset` keeps.
- If `tags.json` can't be read, nothing is published until it's fixed or removed.
- The photographs it hides are hidden in both reports, `report.html` and
  `report_strong_top.html`, so tags saved from either one keep them.

**If you move or rename a hidden photograph,** the next scoring run finds it and it stays hidden.
The run says so when it can't find one: hide that one again. See
[Moving and renaming photographs](#moving-and-renaming-photographs). A finished gallery has no
hide box: tags there belong to each visitor and change nothing for anyone else. To hide
photographs from the web, publish with [`--show-hidden`](#showing-hidden-photographs-on-ghost).

### Hiding with a folder

Some photographs should not be scored, shortlisted, or published — client work,
family pictures, anything that is not yours to license. Rather than moving them
out of the library, put them in a folder named exactly:

```
hide_from_photo_scout
```

Anywhere in the library, at any depth. Everything inside it, including its
subfolders, is left out of:

- the scoring pass — those files are never even opened
- `report.html`, `report.csv` and `shortlist.csv`
- the `--strong-top` report
- anything published to Ghost by `photo_scout_ghost.py`

Two ways to use it:

```
/path/to/photos/2011-06-28 Yellowstone/hide_from_photo_scout/   <- move photos in here
/path/to/photos/2019 Client Work/   ->   renamed to   hide_from_photo_scout/
```

**Nothing is ever deleted or moved.** Your photographs stay exactly where you put
them. Hiding only affects what the reports show.

### It works on photographs you have already scored

You don't need to rescore anything. Hide a folder, run the script again, and those
photographs are gone from the report. Rename it back and they return, just as
quickly. Their scores stay in the database the whole time, so nothing is
recomputed either way.

The mechanism is worth knowing, because it explains one surprise. The database
records each photograph's path as it was when scored. Renaming a folder doesn't
change what's stored, so the script can't hide those rows by matching on the name
alone — instead it checks whether each file is still where it was scored. Anything
that isn't is left out of the report.

That means **photographs you have moved or deleted also drop out of the report**. Moved ones return
at the next scoring run (see [Moving and renaming photographs](#moving-and-renaming-photographs)),
and moving a folder back restores it with no rescore.

### If the drive isn't plugged in

Scoring, `--rescore` and `--reset` need your photographs, so they stop if the library can't be
reached — an external drive unplugged, a network share unmounted. `--report-only` and
`--calibrate` work from what is saved, so they carry on. The existence check is skipped
entirely and the report is built from the database alone. You will see:

```
Note:      /path/to/photos is not reachable, so the report is built from the
           database alone - photographs that have moved or been hidden since
           the last scan may still appear. If you moved the library, give its
           new place with --root.
```

Better to say so than to report that your entire library has vanished.

`photo_scout_ghost.py` follows the same rules when it publishes, with one difference:
if the library can't be reached, it publishes nothing. Without the library there's
no telling which photographs have been hidden since the last scan, so rather than
risk putting them online, it stops and asks you to connect the drive.

### What is and isn't matched

This is about folders. The name must be the whole folder name. Case doesn't matter, and stray spaces are
ignored, so `Hide_From_Photo_Scout` works. These do **not** hide anything:

| Name | Hidden? |
|---|---|
| `hide_from_photo_scout` | yes |
| `HIDE_FROM_PHOTO_SCOUT` | yes |
| `hide_from_photo_scout/2019/raw` | yes, at any depth |
| `hide_from_photo_scout_backup` | no |
| `my_hide_from_photo_scout` | no |
| `hide_from_photo_scout.NEF` | no — that's a file, not a folder |

### Already published to Ghost?

Hiding removes photographs from the next publish, but the images already uploaded
to Ghost stay on its server: Ghost keeps every upload, used or not, and has no way
to delete one. Republish after hiding so the page stops showing them. On a
self-hosted Ghost, `--ghost-cleanup` can then clear them — see
[Clearing old images out of Ghost](#clearing-old-images-out-of-ghost).

---

## 12. Publishing to the web

`photo_scout_ghost.py` publishes the shortlist as a page on a
[Ghost](https://ghost.org) site via its Admin API. It is optional; nothing in the
scorer needs it.

The gallery deliberately shows less than your own report does; see
[A private workbench and a public window](#a-private-workbench-and-a-public-window).
`--all-photos` publishes the MAYBE and LOW photographs too. Publishing again without it
takes them off the page; their images stay where they were uploaded until you clear them
(see [Removing unused files](#removing-unused-files) or
[Clearing old images out of Ghost](#clearing-old-images-out-of-ghost)).

It uploads thumbnails and previews to Ghost, keyed by a hash of
each photograph's relative path, so republishing uploads only photographs that are
new or have changed, and a full rescore re-uploads nothing that hasn't. Ghost keeps
the old copy of an edited photograph; `--ghost-cleanup` clears those. The
published page carries the same searching, sorting and browser-side tagging as the
local report. With `--s3-upload` the images go to a private S3-compatible bucket
instead — see [Hosting images on S3 or B2](#hosting-images-on-s3-or-b2).

**Worth knowing before you publish:** the page shows each photograph's file name
and its folder, and the folder galleries are named after your top-level folders.
Anyone who can see the page can read those names. The rest of the path never
leaves your machine — no drive letter, nothing above the library, and no link
back to your disk — but if a folder is named after a client, a child or an
address, that name goes up with the photographs. Rename the folder, or don't
publish it.

### Getting a Ghost Admin API key

In Ghost admin: **Settings → Advanced → Integrations → Add custom integration**.
Name it anything (`Photo Scout` is a reasonable choice). Ghost then shows you three
things — you want the **Admin API key**, the middle one.

Get the right one. The panel also shows a **Content API key**, which is a single
26-character hex string with no colon in it, and it will not work here: it is
read-only and cannot upload images or create pages. The Admin API key is **89
characters with exactly one colon**, in the form `<24-hex id>:<64-hex secret>`.
Copy the whole thing, including the colon and both halves — copying only the part
after the colon is the single most common mistake.

Check what you have before using it:

```bash
python -c "k='PASTE_HERE'; print(len(k), k.count(':'))"    # expect: 89 1
```

**Passing it on the command line**

Either flag or environment variable; the environment variable is the better habit,
since a `--key` on the command line lands in your shell history.

```bash
# bash / zsh - single quotes, so nothing in the key is interpreted
export GHOST_ADMIN_KEY='<id>:<secret>'
python photo_scout_ghost.py --site https://example.com --slug photo-scout

# or inline, for a one-off
python photo_scout_ghost.py --site https://example.com --key '<id>:<secret>'
```

**Windows PowerShell** uses different syntax for both, and this trips people up:

```powershell
# Set it for this terminal session. Note $env:, and DOUBLE quotes.
$env:GHOST_ADMIN_KEY = "<id>:<secret>"
python photo_scout_ghost.py --site https://example.com --slug photo-scout

# or inline
python photo_scout_ghost.py --site https://example.com --key "<id>:<secret>"
```

Three PowerShell specifics worth knowing:

- **`export` does not exist.** `export GHOST_ADMIN_KEY=...` is a bash-ism; PowerShell
  will not recognize it and the variable will simply never be set.
- **The variable lasts only as long as that terminal window.** Open a new one, or
  reboot, and you have to set it again. To make it permanent for your user account:
  `[Environment]::SetEnvironmentVariable("GHOST_ADMIN_KEY", "<id>:<secret>", "User")`
  — then close and reopen the terminal for it to take effect.
- **Line continuation is a backtick (`` ` ``), not a backslash.** Copying a
  multi-line `bash` example straight into PowerShell fails on the `\` at the end of
  each line. Put the whole command on one line, or swap each `\` for `` ` ``.

To confirm it is set in the current terminal, without printing the secret:

```bash
python -c "import os;k=os.environ.get('GHOST_ADMIN_KEY','');print('set' if k else 'NOT SET', len(k))"
```

**Try it without a key first.** `--dry-run` needs no credentials at all — it builds
the whole page locally so you can see exactly what would be published:

```bash
python photo_scout_ghost.py --site https://example.com --dry-run --emit-html preview.html
```

If the key is wrong you will get `Admin API key must look like <id>:<hex secret>`
before anything is uploaded — see [section 13](#13-troubleshooting).

### Folder galleries

The published page opens on an index of your folders rather than on several
hundred photographs at once. Each folder gets a tile carrying a mosaic of its
four highest-scoring frames, its name, how many are inside and the year; click
one to open that folder, and **‹ All folders** to come back. **All photos** in
the toolbar switches to the flat single-page gallery, and whichever a visitor
chooses is remembered in their browser.

Folders are listed A–Z by name with the date stripped off, so a library filed as
`2010-03-12 - Arches National Park` reads as *Arches National Park*. A subfolder
merges into its parent — `Arches National Park\Publish` is part of the Arches
gallery, not a gallery of its own — so a shoot appears once rather than split
between the frames you kept and the frames you chose from. Inside a merged
gallery the subfolder is still named on each card; the parent's own photographs
drop the label, having nothing to add. Anything sitting loose at the top of your
library collects under **Unfiled**, always last.

The sort box serves both views and each keeps its own choice, so moving between
them never quietly reorders the other. On the index it orders the tiles, opening
on Folder A–Z: Date ranks folders by their newest photograph and Most liked by
their total likes. Unfiled sits at the end of every ordering.

Each view also drops the orderings that say nothing in it. The index has no
**Score** and no **File name**, because a folder is not a photograph and has
neither of its own; inside a folder there is no **Folder A–Z / Z–A**, because
every photograph in there shares it. All photos offers the lot.

Tiles are drawn as folders — a tab on the left, the covers inset so the card
shows around them. The card itself is the same dark panel as every other card
on the page; only the folder shape is colored, in a manila tan pitched at the
same weight as the muted gray already used for dates and counts, so it reads as
part of the same family rather than as a highlight. `--folder-outline "#b09468"`
changes it, and a color too dark to see against that panel is lifted — keeping
its hue — until it clears the 3:1 floor a border needs to be visible at all. Where a heart
service is running, a tile also carries that folder's total likes, and shows
nothing at all when it has none.

A tile's mosaic crops every frame to a landscape window, so a portrait
photograph fills its cell rather than stretching the tile, and every tile in a
row is the same height. Folders with fewer than four photographs use the whole
tile rather than leaving holes in a 2×2.

Everything else keeps working across both views. The band buttons, search, tag
chips and **Liked** filter act on photographs wherever you are: in the index they
leave only folders that still contain a match, and each tile's mosaic updates to
the matching photographs, so a search for *night* leaves every folder wearing its
best night frame. Inside a folder the lightbox walks that folder only and stops
at its edges, and the sort box drops its Folder A–Z and Folder Z–A options,
which sort nothing when every photograph shares the folder. The folder name on a card
opens that folder with the search, tags, rating and **Liked** filter cleared. `--view all`
publishes a page that opens flat instead.

The published gallery has the same slideshow: open a photograph and press
**▶** beside the counter, or `P`, with the same speed button next to it. It runs
through whatever the arrows would have walked — so inside a folder it plays that folder, and in **All photos** it
plays everything the current filter leaves — and the controls fade away while
it does. There is deliberately no Play button on the index or in the toolbar: a
slideshow starts from a photograph you chose.

Every folder and photograph has its own link. The page's address follows what
is open — `…/photos/?folder=arches-national-park` for a folder,
`…/photos/?photo=3f9c1d84b0e77265` for a photograph, which opens inside its
folder so the arrows walk the rest of that shoot. **Copy link** in a folder's
header and in the lightbox puts that address on the clipboard; on a phone the
button reads **Share** and opens the system share sheet instead. Opening things
adds history entries, so a phone's Back button closes the lightbox or returns
to the index rather than leaving the page. Any other query the visitor arrived
with — a referral tag, a campaign parameter — is carried along rather than
dropped.

Links survive republishing and rescoring. A photograph's link is derived from
its path inside your library, and a folder's from its name, so renaming or
moving either breaks links to it — the same rule hearts already follow, since
they are keyed the same way. A dead link lands on the index with a note saying
so.

A folder's photographs are built into the page when you open that folder, not
when the page loads, and the filters run on the published data rather than on
what is on screen — so a search in the index still finds photographs in folders
nobody has opened. The index therefore costs about the same whatever the library
holds: ten thousand photographs open in roughly nine thousand elements instead of
a hundred and seventy thousand. **All photos** is the one view that does build
everything, which is what you asked it for.

### Link previews

Paste a link into Messages, Slack or Facebook and the app fetches the address
with a robot of its own, reads a few `og:` tags out of the HTML and draws a
card. The robot runs no JavaScript, so a shared photograph previews as the
gallery page rather than as the photograph — the page only decides what to show
once it is running in a browser, which is far too late.

`worker/` holds an optional [Cloudflare Worker](https://workers.cloudflare.com/)
that fixes this for sites behind Cloudflare. It sits in front of the one page
your gallery lives on, reads the photograph list the page already carries, and
writes the right tags into the response: a photograph link previews as that
photograph, a folder link as that folder's highest-scoring frame with a count
underneath. Nothing is generated, uploaded or registered, so nothing can fall
out of step — republish the gallery and the previews follow.

It is optional and separate. The gallery works exactly as before without it,
and none of the scoring or publishing scripts know it exists. Ordinary visits
are passed straight through: a request with no `?photo=` or `?folder=` never
reaches the preview code at all, and any failure falls back to serving the page
unchanged. `worker/README.md` has the setup, which is a few minutes of work in
the Cloudflare dashboard, and `worker/wrangler.toml.example` is a starting
configuration. On the free plan the traffic this sees — link previews only —
costs nothing.

### Members-only galleries

`--access` decides who may open the published gallery, using Ghost's own
membership system: `public`, `members` (anyone signed in), `paid` (paying
members), or `tiers` with `--tiers "Gold,Silver"`. Ghost enforces it on the
server. A visitor without access sees your theme's sign-in prompt and never
receives the gallery. Sign-in, magic-link emails and sign-up are all Ghost's;
nothing in Photo Scout handles accounts.

A new page is public unless `--access` says otherwise. Republishing *without*
`--access` leaves an existing page's access exactly as it is, so a gallery you
restricted in Ghost admin is never opened up by a routine update. `--access
public` opens it deliberately, and the run says what it changed from.

Three things to know before relying on it:

- **The photographs stay reachable by direct link.** Page access covers the
  page, not the files: Ghost serves uploaded images to anyone with the address,
  signed in or not. In practice:
  - An image address a member copies, or a photograph they save and send on,
    opens for anyone. Removing that member later doesn't break the links they
    already have.
  - Restricting a page that was public doesn't recall anything already shared.
  - Addresses aren't listed anywhere, but they aren't secret either. File names
    come from a hash of each photograph's path in your library, and with hearts
    enabled, the public count endpoint lists the ID of every hearted
    photograph.
  - To withdraw a photograph, hide it so the next publish leaves it out, then
    delete its file from `content/images/` (and purge it from Cloudflare's
    cache if your site sits behind it).

  Treat a restricted gallery's photographs as unlisted rather than private,
  unless they are hosted in a bucket behind the image Worker — see
  [Hosting images on S3 or B2](#hosting-images-on-s3-or-b2), which checks every
  photograph against Ghost's own decision.
- **Members-only is only as private as your sign-up.** If anyone may join your
  site, "members only" means "give us an email address first". For a private
  gallery, set membership to invite-only in Ghost (Settings → Membership).
- **Link previews show nothing private.** A preview robot is a signed-out
  visitor, so with the optional Worker a shared link to a restricted
  photograph draws a plain card, never the photograph. Do not set Cloudflare to
  cache the gallery page itself, though: it could store a signed-in member's
  view and hand it to everyone.

### Hosting images on S3 or B2

`--s3-upload` puts the gallery's thumbnails and previews in a private bucket
instead of Ghost's storage — Backblaze B2, Amazon S3, or any other service that
speaks the S3 API. The local report is unaffected, and without the flag the
publisher works exactly as before.

It also takes less space. Ghost keeps each upload plus its own compressed copy, while a
bucket holds only the upload. For example, a gallery of about 2,700 photographs would use
about 500 MB in a bucket, or about 850 MB in Ghost. These are estimates based on our own
test photographs; your mileage may vary.

A small Cloudflare Worker, `worker/images.js`, serves the photographs from your
own domain at `/psc-img/`. The bucket itself stays private, so a photograph can
only be fetched through the Worker, and the Worker only hands one over to a
visitor Ghost would show the gallery to:

1. When the gallery opens, it asks the Worker for a pass.
2. The Worker fetches the gallery page from Ghost with that visitor's sign-in
   cookie. If Ghost includes the gallery, the visitor gets a signed pass for it,
   good for an hour and renewed while the page stays open; if not, they get
   nothing.
3. Every photograph after that checks the pass, then comes from Cloudflare's
   cache or the bucket.

The rule is Ghost's own, so `members`, `paid`, tiers, draft previews, and any
change you make later in Ghost admin all apply to the photographs as well as
the page. A copied image address does not open for anyone without access.

```powershell
pip install -r requirements-s3.txt
python photo_scout_ghost.py --site https://example.com --slug photo-scout --access paid `
  --s3-upload my-gallery/photo-scout --s3-profile b2-gallery
```

| Flag | Purpose |
|---|---|
| `--s3-upload bucket/folder` | Upload images to this bucket and folder (`s3://` in front is optional). Each gallery gets its own subfolder, named after the slug it was first published under |
| `--s3-profile NAME` | A profile in `~/.aws/credentials` and `~/.aws/config` holding the key and the endpoint. Otherwise the standard `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` variables. Keys are never taken on the command line |
| `--s3-endpoint URL` | The service's endpoint when the profile does not set one, e.g. `https://s3.us-west-004.backblazeb2.com`. Leave it out for Amazon S3 |
| `--s3-provider aws\|b2\|s3` | Which kind of service it is, when the endpoint does not make that obvious |
| `--s3-image-url URL` | Where the gallery loads images from. Defaults to `/psc-img` on your site, the Worker's route |
| `--s3-check` | Test the whole path — upload a file, fetch it back through the Worker, delete it, read the bucket's rules — and stop. Run it once after setup |
| `--s3-delete [list\|soft\|delete\|force]` | After publishing, find the files in this gallery's bucket folder that it no longer uses. `list` (the default) shows them and the bucket's lifecycle; `soft` removes them recoverably, following the bucket's versioning and lifecycle; `delete` erases them now; `force` erases them past the more-than-half warning. See [Removing unused files](#removing-unused-files) |
| `--yes`, `-y` | Answer yes to any question the run stops to ask, such as confirming `--s3-delete`, so it can run unattended. It never replaces a page Photo Scout did not make. Use with caution |

Each image is named for its content as well as its photograph, so an edited
photograph goes up under a new name and every name can be cached for a year.
Republishing uploads only what is new or missing from the bucket, and a file
another computer already uploaded is recognized rather than sent twice.

The run warns when a bucket rule would move the gallery to Glacier or another
archive class, or delete its files after so many days: either would break the
gallery weeks later rather than now. Uploads always go in as Standard storage.

#### Removing unused files

The gallery's folder in the bucket collects files it no longer uses: the old
version of an edited photograph, and photographs since hidden or dropped from the
shortlist. Nothing is deleted unless you ask. When there is something unused, the
run says how much, and `--s3-delete` deals with it after the page is published:

| | |
|---|---|
| *(no flag)* | Nothing deleted. A note says how many files are unused, if any |
| `--s3-delete` or `--s3-delete list` | Lists the files `soft` would remove, grouped, each with its size, upload date and when the bucket's lifecycle rule would erase it once soft-deleted, plus a total of the hidden and older copies `delete` and `force` also erase. Says what the bucket's versioning and lifecycle rules do with deleted files. Works with `--dry-run` too |
| `--s3-delete soft` | Lists the files as `list` does, asks, then deletes them the bucket's usual way. Where the bucket keeps versions — Backblaze B2 shows them as "(hidden)", Amazon S3 calls them delete markers — they can be restored until the bucket's lifecycle rule erases them. Where it keeps none, they are gone at once |
| `--s3-delete delete` | Shows the totals, asks, then erases them now: every version, including hidden copies already in the folder. This can't be undone |
| `--s3-delete force` | The same as `delete`, even when that is more than half the gallery's files. It still asks |

`soft` and `delete` stop with a warning instead of asking when they would remove
more than half the gallery's files; `force` is the way past it.

A removal covers three things: Photo Scout images in the gallery's folder that the
gallery no longer shows; anything else in that folder, which this tool never puts
there; and `--s3-check` test files over an hour old. It never touches the images the
gallery shows, and never looks outside the gallery's own folder, so other galleries
are safe. `soft`, `delete` and `force` remove nothing if another page or post shows an
image from the folder. A gallery you delete from Ghost leaves its folder behind for you to
remove in the bucket yourself; [`--list-galleries`](#finding-your-galleries) finds them.

Each option asks before doing anything; adding `--yes` skips the interactive
confirmation prompts and acts immediately. Use with caution. Without `--yes` and with
nobody at the keyboard, such as a scheduled task, the answer is no. Nothing is
removed if publishing the page failed, and `soft`, `delete` and `force` are refused
on a dry run.

Setup — the bucket, its two keys, and the Worker — takes about fifteen minutes
and is in [`worker/IMAGES.md`](worker/IMAGES.md). On Cloudflare's free plan the
Worker handles roughly a thousand gallery visits a day; every photograph is one
Worker request, cached or not.

### Clearing old images out of Ghost

Images uploaded to Ghost stay on its server for good: Ghost keeps every upload
even when nothing uses it, and its API can upload images but cannot list or delete
them. After a gallery moves to a bucket, or photographs leave the shortlist, their
Ghost copies stay behind. `--ghost-cleanup` clears them on a **self-hosted Ghost
installed with Docker** — Ghost's own Docker setup, in `/opt/ghost`. It runs
instead of publishing:

| | |
|---|---|
| `--ghost-cleanup` | Explains the two options below. Contacts nothing and changes nothing |
| `--ghost-cleanup list` | Reads every post and page through the Admin API — drafts and scheduled ones too — lists the images Photo Scout uploaded that none of them uses, and writes `ghost-quarantine.sh` to `_photo_scout`. Changes nothing on the site |
| `--ghost-cleanup forget` | After the script has run: checks the moved images are gone from the site, then removes them from the upload record, so a gallery that needs them on Ghost later uploads them again. Needs only `--site` |

What counts as in use is decided fresh each time, from what the site's posts and
pages show right now. A gallery can move between Ghost and a bucket and back as
often as you like: its Ghost copies are only listed while nothing uses them, and
a photograph shared with a gallery still on Ghost keeps its copy.

Copy `ghost-quarantine.sh` to the server and run it there:

```bash
sh ghost-quarantine.sh --list    # every file it would move
sh ghost-quarantine.sh           # move them, after asking
```

It asks Docker where Ghost's content folder is (`--content DIR` names it
instead), finds every image named like a Photo Scout upload — with Ghost's
resized copies and the originals it keeps, and older copies of edited photographs
that the record no longer knows — and leaves anything a post or page used when
the script was written. The rest move out of Ghost's content folder into a new
`psc-quarantine-<date>` folder in the folder you run it from, after it asks. Ghost
stops serving them, but nothing is deleted. That folder also holds `restore.sh`,
which puts every file back:

```bash
sh psc-quarantine-2026-12-12/restore.sh
```

When you're sure the site is fine, deleting the folder removes them for good:
`rm -r psc-quarantine-2026-12-12`.

Run it as a user who can use Docker and change Ghost's content folder; on a typical
install that is the account you set Ghost up with. If yours can't, it stops before
moving anything and says to run it with `sudo`. It runs on the server itself rather
than inside the container, so the quarantine folder survives Ghost updates, and
Ghost keeps running throughout.

It never moves anything uploaded after it was written, but write it again with
`list` if the site's posts change before you run it. It always makes a new folder
— `psc-quarantine-<date>-2` and so on when the name is taken — and never writes
over a file, and `restore.sh` never puts a file back over one Ghost has again.
LIMITATIONS.md lists what it can't do.

**Ghost(Pro) is not supported.** It gives no access to the server's files, so
images uploaded there cannot be removed. On Ghost(Pro), use `--s3-upload` from the
start. Publishing at all needs the Admin API, which Ghost(Pro) includes from the
Publisher plan up.

### Updating, renaming and deleting a gallery

Before anything is uploaded, the run shows where the gallery is going, what will be on it and how
much will be sent, and asks once. `--yes` answers in advance, which an unattended run needs. It also
checks whether a page is already at `--slug`:

- **A Photo Scout gallery is there.** It shows the page as it is now and as it will be. Anything to look at first is marked `!`, such
  as hidden photographs going on the page, a change of access, or the page going offline, because
  `--status` is `draft` unless you say otherwise.
- **Photo Scout didn't make the page.** The run stops. Such a page is never replaced, not even
  with `--yes`.

It looks again just before saving, in case the page changed while the images were uploading. The
run ends with the page's address and anything left to do. On a screen both are in color; set
`NO_COLOR` to turn that off.

**You can rename a gallery in Ghost** by changing the page's URL there. Photo Scout keeps each
page's ID, which stays the same, so it recognizes the gallery at its new address:

- Publishing to the **new** slug updates it as usual.
- Publishing to the **old** slug asks whether to update the renamed gallery, make a separate one
  at the old address, or stop. With nobody at the keyboard it stops; `--new-gallery` chooses a
  separate one.
- In a bucket, the gallery keeps its folder under the old name, so nothing is uploaded again. A
  separate gallery at the old slug gets its own folder, such as `utah-2`.
- Visitors keep their tags, which go with the gallery rather than its address.

Links to the old address stop working unless you add a redirect in Ghost.

**You can publish a deleted gallery again** with the same `--slug`. The run says it was deleted. Images still in the bucket are
used again. Its access setting went with the page, so if it was limited to members, the run warns
you that the new page is open to everyone.

#### Finding your galleries

```powershell
python photo_scout_ghost.py --list-galleries
```

On its own, this lists what was published from this computer, and needs no keys. Add more to see
more:

| Add | To see |
|---|---|
| `--site https://example.com`, with the Ghost key set | Each gallery's page, and whether it is published, a draft, renamed or deleted |
| `--s3-upload bucket/folder`, with its profile or keys | What is in the bucket now: files, sizes, and how many no gallery uses. This finds folders left by deleted galleries |

It deletes nothing in Ghost or the bucket. To remove a deleted gallery's images, delete its folder
in your bucket's console, and only that folder. The next `--list-galleries` with both of the above
then drops the gallery from the list. For a deleted gallery with its images in Ghost, it asks
whether to stop listing it, since Ghost can't say whether the images are gone. For unused files in a gallery that is still there, see
[Removing unused files](#removing-unused-files). For images stored in Ghost, see
[Clearing old images out of Ghost](#clearing-old-images-out-of-ghost).

A publish with `--s3-upload` also mentions deleted galleries that still have files in the bucket.

### Showing hidden photographs on Ghost

A Ghost page never has the photographs you've hidden, unless you ask for them with
`--show-hidden`. That page then works like a local report: a **hide** box under every
photograph, the **Visible** and **Hidden** buttons, and the hidden photographs among the rest.
It's a way to look a gallery over, and change what's hidden, from a phone or another computer.

```bash
python photo_scout_ghost.py --site https://example.com --show-hidden --status draft
```

It says what that means and asks before uploading anything. `--yes` answers in advance; with
nobody there to answer, nothing is published.

**What it exposes:**

- **Anyone who can open the page can see the hidden photographs**, with one press of **Hidden**.
  Their names and folder names are in the page as well. Keep it a draft, or limit it with
  `--access members`, `paid` or `tiers`.
- **Their images are uploaded, and stay there after you take them off the page.** Images stored
  in Ghost open for anyone who has their link, even when the page is a draft or members-only.
  With `--s3-upload`, the image Worker applies the page's own access to them.
- **It is the same page.** `--status draft` takes a live gallery offline until you publish it
  again. To leave that one alone, use another `--slug`, and delete the extra page when you've
  finished: Ghost cleanup counts images on a draft as still in use.

It doesn't change which ratings are published: a hidden photograph rated MAYBE or LOW needs
`--all-photos` as well. With both flags, one question covers both.

Photographs in a `hide_from_photo_scout` folder never appear, with or without the flag.

**To change what's hidden from there:**

1. Tick or untick **hide**. Your choices stay in that browser until you save them.
2. Press **Save tags & hidden** and put the file, `psc-web-hidden.json`, in the output folder
   (`_photo_scout/`). A name like `psc-web-hidden (1).json` is fine too.
3. The next run of either script puts the choices in `tags.json`, where the local report finds
   them, and renames the file to `psc-web-hidden.json.done`.

The tags in that file load back into the Ghost page with **Load tags**. Photo Scout itself only
takes what was hidden or unhidden.

**To take them off again**, publish without `--show-hidden`. Their images are still on the server
at that point, so clear them out as well: `--s3-delete soft` on that same run for a bucket, or
`--ghost-cleanup list` afterward for a self-hosted Ghost. Before that run they still count as in
use, so cleaning up first does nothing.

### Accessibility

Both pages — the local report and the published gallery — are built to meet
**WCAG 2.2 Level AA**, and `tests/_selftest_a11y.py` measures it in a real
browser on every run rather than checking that the attributes are present.

What that means in practice: every thumbnail, folder tile and arrow is a real
button, so the whole gallery works from the keyboard; opening a folder or a
photograph moves focus to where you would want it and closing gives it back;
the overlay is a modal dialog that Tab cannot walk out of and Escape closes;
every control has a name a screen reader can read; filter counts and messages
are announced; text meets the contrast floor and pointer targets are at least
24 pixels; and the page reflows to 320 pixels without scrolling sideways.

One judgment call is left as it is. The buttons carry a quiet 1px border that
does not by itself meet the 3:1 figure for a non-text boundary. Each one is
identified by its label, which does clear the text threshold comfortably, and
raising every border would change the look of the page substantially. If you
would rather have it, the border colors are in one block of the stylesheet.

### Fitting the gallery to your theme

The page is one self-contained block dropped into a normal Ghost page, so it
inherits whatever spacing your theme gives its content. Three flags adjust the fit:

| Flag | Effect |
|---|---|
| `--title "Best of 2011"` | Heading above the gallery. **Blank by default**, which also collapses the theme's heading band so the photographs start at the top of the page |
| `--title-size compact` | What to do with your theme's own heading band. `compact` trims its padding and brings the title down to a sensible size; `keep` leaves the theme untouched; `hide` removes the heading entirely. Defaults to `hide` when `--title` is blank, `compact` otherwise |
| `--description "…"` | What a link to the gallery says underneath its title in a chat app, a social card or a search result. A sensible generic line by default; `--description ""` leaves whatever you have written in Ghost admin. Folder and photograph links are answered separately — see [Link previews](#link-previews) |
| `--access members` | Who may open the gallery: `public`, `members` (anyone signed in), `paid` (paying members), or `tiers` with `--tiers`. A new page is public unless this says otherwise; republishing without it leaves an existing page's access exactly as it is. See [Members-only galleries](#members-only-galleries) |
| `--tiers "Gold,Silver"` | With `--access tiers`: which tiers may open it, by name or slug. Checked against your site before anything is uploaded |
| `--gap 8` | Space above and below the gallery (default 8). Themes often set a large margin here — Ghost's own default is `max(12vmin, 64px)`, which is a visible hole on a tall screen. This replaces it. Negative values tuck the gallery up closer |
| `--max-width 1800` | How wide the grid may grow, in pixels |
| `--column-width 260` | Minimum column width; smaller means more columns |
| `--all-photos` | Publish every rating: adds the MAYBE and LOW photographs, and a button for each. Without it only TOP PICK and STRONG are published. Asks first, saying how many it adds and who will be able to see them; `--yes` answers in advance. Near-duplicates and photographs you've hidden are still left out |
| `--show-hidden` | Include the photographs you've hidden with the **hide** box, with the hide boxes and the **Visible** and **Hidden** buttons. Without it they are never published. Asks first (see [Showing hidden photographs on Ghost](#showing-hidden-photographs-on-ghost)) |
| `--new-gallery` | When the gallery that was at `--slug` has been renamed in Ghost: make a new, separate one there without asking. See [Updating, renaming and deleting a gallery](#updating-renaming-and-deleting-a-gallery) |
| `--list-galleries` | List your galleries and stop. See [Finding your galleries](#finding-your-galleries) |
| `--no-tags` | Leave tagging out of the page: no tag box, no Save tags or Load tags, no tags in the search box |
| `--view all` | Open the gallery flat, every photograph on one page, instead of on the folder index. A visitor can switch either way whatever this is set to |
| `--folder-outline "#b09468"` | Outline color of the folder tiles. The tiles keep the page's own background; a color too dark to see against it is lifted until it is |
| `--insecure-http` | Allow a plain `http://` site or heart endpoint. Refused by default: the Admin API key is full write access to your site, and http puts it on the wire in the clear. Loopback addresses are exempt without the flag |

A page still needs a name in Ghost's admin list, so when `--title` is blank it is
filed as **Photo Scout Gallery** — an empty title is not reliably accepted by the
API and can land as "(Untitled)". Nothing on the page displays it; the heading is
hidden. The run says which name it used, and `UNTITLED_GHOST_TITLE` at the top of
the script changes it. Pass `--title-size` explicitly if you want the stand-in
shown as a heading after all.

Both spacing flags reach slightly outside the gallery itself, so they are scoped
to pages that actually carry one: the script marks the document with a
`psc-host` class and its rules are written against that. No other page on your
site changes, and a theme whose heading uses class names the script does not
recognize simply keeps its own spacing.

`hearts/` is a small optional service that lets visitors "like" photographs on the
published page, with the tallies stored in SQLite beside your site rather than
anywhere else. It stores no accounts, no IP addresses and no raw visitor
identifiers, and the gallery is fully functional when it is switched off or
unreachable. `DEPLOY_hearts.md` walks through installing it; `SPEC_hearts.md`
documents the design and its trade-offs.

---

## 13. Troubleshooting

Failures whose cause is a long way from where the error appears.

Problems with the install itself, including a graphics card that isn't used, are in
[INSTALL.md](INSTALL.md#troubleshooting).

### CLIP imports, but every score looks like nonsense

`transformers` v5 changed CLIP's return type: `get_image_features()` returns a
`BaseModelOutputWithPooling` rather than a tensor. The script handles v4 and v5,
and validates that the embedding really is 768-wide — a wrong width would produce
confident nonsense instead of an error. If you have patched this area, keep that
check.

### Nothing reaches `TOP PICK`, and every score sits in the middle

The scale has not been calibrated. It needs at least **30 scored photographs**
before percentiles mean anything; below that it falls back to the shipped defaults,
which squash everything together. Score a few more folders, or force a fit:

```bash
python photo_scout.py --calibrate
```

### Package files being scored as photographs

A Python virtual environment inside the library. The walker detects `pyvenv.cfg`
and prunes the environment's subdirectories, but keeping the venv outside the
library is cleaner.

### `ERROR: Admin API key must look like <id>:<hex secret>`

The key reaching the script is not a Ghost Admin API key. Three causes, in
descending order of likelihood:

- **It's the Content API key.** That one is 26 hex characters with no colon, is
  read-only, and cannot upload or publish. Take the middle key in the integration
  panel, not the first.
- **Only the secret half was copied.** A 64-character string with no colon is the
  right key with its `id:` prefix missing. Copy the whole 89-character value.
- **A stray character came along.** Quotes, a trailing space, or a line break from
  a wrapped terminal. `python -c "k='PASTE'; print(len(k), k.count(':'))"` should
  report `89 1`.

A companion error, `The secret half of the Admin API key is not hex`, means the
colon is there but what follows it is not a 64-character hex string — usually a
truncated paste.

### `ERROR: an Admin API key is required`, but you just set one

The environment variable is not set **in the terminal you are running from**. It
does not travel between windows, and it does not survive a reboot. In PowerShell
note that `export` silently does nothing — the syntax is
`$env:GHOST_ADMIN_KEY = "<id>:<secret>"`. See
[section 12](#getting-a-ghost-admin-api-key) for making it permanent, and for
checking whether it is set without printing the secret.

### Uploads to Ghost fail with `error code: 1010`

That is **Cloudflare's Browser Integrity Check, not Ghost** — the request never
reached your site. The publisher sends a real User-Agent to avoid it. If it still
fires, add a WAF rule in the Cloudflare dashboard to skip Browser Integrity Check
for `/ghost/api/*`. The script prints the exact rule when it hits this, along with
guidance for 401, 403 and 413.

### `it redirects to ..., and the key was not sent there`

The address in `--site`, `--admin-url` or `--hearts-url` forwards to a different
one, such as `example.com` to `www.example.com`. A key is never sent on to an
address you did not give. If the one in the message is yours, use it instead.

### The Ghost page publishes, but the images are broken

Check that `--site` matches your public domain. Image paths are stored
site-relative, so they resolve against whatever domain serves the page — which is
also why the API can live on a separate admin host.

### Heart buttons appear, but clicking one fails

The service was not told about the photographs, because it was unreachable or refused
the token when you published. The run ends with a `WARNING: could not...` line when
that happens. Fix it without republishing:

```bash
HEARTS_ADMIN_TOKEN="<token>" python photo_scout_ghost.py \
  --site https://example.com --hearts-url /api/hearts --hearts-register-only
```

---

## 14. License

Copyright (c) 2026 Brian's Life LLC

Photo Scout is released under the **MIT License** —
`SPDX-License-Identifier: MIT`. You may use, copy, modify, merge, publish,
distribute, sublicense and sell it, in open or closed-source work, as long as
the copyright notice and the license text go with it. It comes with no
warranty. See the [LICENSE](LICENSE) file for the full text.

### The models and libraries are separately licensed

The MIT License covers this project's own code, with one exception:
`musiq.py` is a PyTorch port of Google Research's MUSIQ and stays under the
**Apache License 2.0** (see [LICENSE-APACHE](LICENSE-APACHE)). The MIT License
also does not cover the model weights the script downloads on first run, or the
packages it installs, which carry their own terms and are not distributed here:

| Component | Where it comes from |
|---|---|
| CLIP ViT-L/14 | OpenAI, downloaded via Hugging Face |
| LAION-Aesthetic V2 predictor head | LAION |
| MUSIQ AVA checkpoint | Google Research, Apache 2.0 |

One of them matters for commercial use:

- **`pillow-heif`'s prebuilt packages bundle libheif and libde265 (LGPL) and
  the x265 encoder (GPL).** Installing it with pip is unaffected; shipping those
  files inside a product of your own brings their terms with it.

Check the licenses yourself before using this commercially.

### And a word on the output

Scores are a triage aid, not a verdict on a photograph. They rank pictures against
each other on aesthetic quality; they do not know what a photograph is
worth, and they are not a substitute for your own eye. Section 7 is honest about
what these models can and cannot see.

---

## 15. Contributing

Contributions are welcome — bug reports especially, since most of the interesting
faults in this project were found by someone running it against a real library.

Full detail — ground rules, how to run the tests, style — is in
[CONTRIBUTING.md](CONTRIBUTING.md). The essentials:

### Ground rules

**The photo library is read-only, always.** No feature may write, move or delete
anything inside `--root`. This is the one rule with no exceptions, and
`tests/_selftest_readonly.py` exists to prove it.

**Prove it, don't assert it.** The test suites live in `tests/`; run them
with `python tests/run_all.py`. Several real bugs here were
caught only because a test drove an actual browser rather than inspecting the
generated HTML. When you fix something, add the test that would have caught it, and
check it fails without your fix.

**Report vulnerabilities privately.** [SECURITY.md](SECURITY.md) says what is in
scope and where to send it. Please don't open a public issue for one.

**Comments explain why, not what.** The code is read far more often than it is
written, frequently by someone who is not a professional developer. A comment that
records the reasoning behind a non-obvious choice — or the bug that a line exists to
prevent — earns its place. One that restates the syntax does not.

### Style

Plain Python, no framework. Standard library wherever it is reasonable — the heart
service is Flask because that is genuinely simpler than hand-rolling one, but the
Ghost client mints its own JWTs rather than adding a dependency for thirty lines of
HMAC. Keep it that way unless a dependency really pays for itself.

---

## 16. References

The models, datasets and published methods Photo Scout uses. The numbers in the text
above link here. BibTeX for all of them is in
[docs/references.bib](docs/references.bib).

**Models and their training data**

1. <a id="ref-1"></a>Schuhmann, C. (2022). *LAION-Aesthetics.* LAION.
   [Post](https://laion.ai/blog/laion-aesthetics/) ·
   [code and weights](https://github.com/christophschuhmann/improved-aesthetic-predictor).
   The first aesthetic score.
2. <a id="ref-2"></a>Radford, A., et al. (2021). *Learning Transferable Visual Models
   From Natural Language Supervision.* ICML.
   [Paper](https://proceedings.mlr.press/v139/radford21a.html).
   CLIP: matches subjects, and feeds LAION's score.
3. <a id="ref-3"></a>Ke, J., Wang, Q., Wang, Y., Milanfar, P., & Yang, F. (2021).
   *MUSIQ: Multi-Scale Image Quality Transformer.* ICCV.
   [DOI](https://doi.org/10.1109/ICCV48922.2021.00510).
   The second aesthetic score; `musiq.py` is a port of Google's code.
4. <a id="ref-4"></a>Murray, N., Marchesotti, L., & Perronnin, F. (2012). *AVA: A
   Large-Scale Database for Aesthetic Visual Analysis.* CVPR.
   [DOI](https://doi.org/10.1109/CVPR.2012.6247954).
   The ratings our MUSIQ model learned from.

**Methods in the checks**

5. <a id="ref-5"></a>Zhuo, S., & Sim, T. (2011). *Defocus map estimation from a single
   image.* Pattern Recognition, 44(9).
   [DOI](https://doi.org/10.1016/j.patcog.2011.03.009).
   Blurring an edge by a known amount to work out how blurred it already was. The
   sharpness check uses the same approach.
6. <a id="ref-6"></a>Krawetz, N. (2013). *Kind of Like That.* The Hacker Factor Blog.
   [Post](https://www.hackerfactor.com/blog/index.php?/archives/529-Kind-of-Like-That.html).
   The difference hash that finds near-duplicates.

**Models we tried and left out**

7. <a id="ref-7"></a>Talebi, H., & Milanfar, P. (2018). *NIMA: Neural Image
   Assessment.* IEEE Transactions on Image Processing, 27(8).
   [DOI](https://doi.org/10.1109/TIP.2018.2831899).
8. <a id="ref-8"></a>Hosu, V., Lin, H., Szirányi, T., & Saupe, D. (2020). *KonIQ-10k:
   An Ecologically Valid Database for Deep Learning of Blind Image Quality
   Assessment.* IEEE Transactions on Image Processing, 29.
   [DOI](https://doi.org/10.1109/TIP.2020.2967829).
   The dataset behind the version of MUSIQ we tested for technical quality.
9. <a id="ref-9"></a>Su, S., et al. (2020). *Blindly Assess Image Quality in the Wild
   Guided by a Self-Adaptive Hyper Network.* CVPR.
   [DOI](https://doi.org/10.1109/CVPR42600.2020.00372). HyperIQA.
10. <a id="ref-10"></a>Zhang, W., Zhai, G., Wei, Y., Yang, X., & Ma, K. (2023). *Blind
    Image Quality Assessment via Vision-Language Correspondence: A Multitask Learning
    Perspective.* CVPR.
    [Paper](https://openaccess.thecvf.com/content/CVPR2023/html/Zhang_Blind_Image_Quality_Assessment_via_Vision-Language_Correspondence_A_Multitask_Learning_CVPR_2023_paper.html).
    LIQE.

**Background to the sharpness check**

11. <a id="ref-11"></a>Marziliano, P., Dufaux, F., Winkler, S., & Ebrahimi, T. (2002).
    *A No-Reference Perceptual Blur Metric.* ICIP.
    [DOI](https://doi.org/10.1109/ICIP.2002.1038902).
    Earlier work that judges blur by how wide the edges are.
12. <a id="ref-12"></a>Crété, F., Dolmière, T., Ladret, P., & Nicolas, M. (2007). *The
    Blur Effect: Perception and Estimation with a New No-Reference Perceptual Blur
    Metric.* SPIE 6492.
    [DOI](https://doi.org/10.1117/12.702790).
    Earlier work that judges blur by blurring the photo again.
13. <a id="ref-13"></a>Canny, J. (1986). *A Computational Approach to Edge Detection.*
    IEEE Transactions on Pattern Analysis and Machine Intelligence, 8(6).
    [DOI](https://doi.org/10.1109/TPAMI.1986.4767851).
    Finding an edge where brightness changes fastest.
14. <a id="ref-14"></a>Pech-Pacheco, J. L., Cristóbal, G., Chamorro-Martínez, J., &
    Fernández-Valdivia, J. (2000). *Diatom Autofocusing in Brightfield Microscopy: A
    Comparative Study.* ICPR.
    [DOI](https://doi.org/10.1109/ICPR.2000.903548).
    The older sharpness measure, kept as the `sharpness` column in the CSV files. It
    doesn't affect the score.

Measuring edges in four directions, letting only the cleanest ones count, and the
cutoffs are Photo Scout's own. The cutoffs were set on hand-labeled photographs
([LIMITATIONS.md](LIMITATIONS.md) has the results).

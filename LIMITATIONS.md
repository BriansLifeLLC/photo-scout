# Limitations

What Photo Scout cannot do, gets wrong, or does only approximately. Read this
before deciding whether it fits your work.

Most of these are design decisions rather than bugs. Where a workaround exists it
is named. Bugs belong in the issue tracker.

---

## Scoring

**These are ranking tools, not judges.** No model knows which of your photographs
is the good one. The models measure *components* of that judgment and the script
combines them; the result is a triage aid for cutting thousands of photographs down to a few
hundred worth your attention. Use your own eye from there, and don't delete anything
on the strength of a `LOW` rating.

**LAION-Aesthetic reflects the average taste of its raters**, which skews toward
saturated, high-contrast, conventionally pretty images. It reliably under-rates
subtle, minimalist and high-key work — which in fine-art landscape is often the
strongest work in the folder. This is the single biggest caveat in the project.

**MUSIQ learned from a photography contest site** (AVA, rated by DPChallenge
members), so it rewards what that community rewarded. Blending it with LAION
keeps either crowd from deciding alone, but neither is your taste.

**Blur is caught only in part.** On 281 hand-labeled photographs the check
noted 51 of 62 blurry ones, and wrongly noted 15 of 219 good ones. Camera shake
is the hardest, with 14 of 19 noted. The check works on a 1600px copy, so blur
that shows only at full size passes. It cannot tell intended motion (a pan, a
zoom burst) from an accident. An exposure of a second or more is taken as
intended and costs no points, so a long exposure that missed focus keeps its
score, with the note. A subject that moved against a sharp background is not
detected, and neither is focus that landed beside the face. Frames with almost
no edges, such as fog, an empty sky or a nearly black night scene, are not
judged. A photograph that is flagged is penalized, not removed.

**Subject score saturates.** On a focused library CLIP recognizes almost
everything as on-subject, so that axis pins near 100 and adds roughly the same
constant to every photograph. It carries only 0.15 for that reason. It still does
real work pushing snapshots and test frames down; it just cannot separate one good
landscape from another. See README §8.

**Scores are not comparable across libraries**, or across recalibrations of the
same one. Calibration fits the scale to whatever has been scored so far, so a
`TOP PICK` means "top 5% of this library", not an absolute standard.

**Fewer than 30 scored photographs and calibration will not run** — percentiles
across a handful of images are meaningless. Scores fall back to the shipped
defaults, which squash everything into the middle. Score a few folders first.

**Resolution is excluded from the score by design**, which cuts both ways. A
gorgeous 2 MP frame and a gorgeous 45 MP frame get the same number, so the report
will happily put a photograph at the top that is too small for the license you had
in mind. The dimensions are printed on every card, in the lightbox and in the CSV
precisely because the tool is refusing to make that call for you. Sort the CSV by
`megapixels` if you need a hard cut-off.

**The line under each thumbnail is a readout, not a critique.** It reports the
aesthetic score, the subject CLIP matched, and any quality check the photograph tripped.
Nothing there was written by a model that looked at the picture. For real written
critique, run a local vision-language model over the shortlist as a second pass.

---

**An output folder holds one library.** A second one needs its own `--out`. There is no way to
combine two in one report, except to put them under one folder and use that as `--root`.

**A few moved photographs count as new.** Most are recognized and keep everything (README, "Moving and
renaming photographs"). These are not: a photograph edited as well as renamed between two runs,
identical copies that all moved at once, one that went to another library, and a clip whose modified
date was lost. They are scored again, and lose their tags and hearts. If one was hidden, hide it again
before publishing.

## Near-duplicates

**A long, slow change is split into several groups.** Every photograph in a group has to
match the group's best frame, so a sunset shot over an hour shows a few frames rather than
one. If too many alike are shown, raise `PHASH_HAMMING_THRESHOLD` from 5; if different
photographs are grouped, lower it toward 2.

**A copy filed in another folder is recognized by its capture time.** One whose date was
stripped or changed on export, and that was also edited, shows up beside the original.

Duplicates are flagged, never deleted — there is a checkbox in the report to
reveal them.

---

## Files and formats

**RAW scoring uses the camera's embedded JPEG preview**, not a neutral demosaic.
That is about 40x faster and irrelevant to ranking, but it means the score
reflects your camera's rendering — its color science, contrast curve and sharpening.
Two bodies photographing the same scene will not score identically. Where a
preview is missing or too small, it falls back to a half-resolution demosaic.

**Formats are a fixed list** (see `RAW_EXTENSIONS`, `STD_EXTENSIONS` and
`VIDEO_EXTENSIONS` at the top of `photo_scout.py`). Sigma's `.x3f` and GoPro's
`.gpr` are missing because the RAW library can't read them. Notably `.psd` is
**not** included: a layered composite is finished work, not a candidate for
triage.

**HDR HEIF files are read without tone mapping.** 10-bit HEIF is brought down to
8 bits like everything else, which suits ordinary files. An HDR one — Canon
writes HEIF only in HDR PQ mode, and Sony can write HLG — comes out flatter and
duller than it looks on an HDR screen, and scores lower for it. Where the camera
also wrote a RAW, score that.

**A Live Photo clip is recognized by its name and length.** A `.mov` of four
seconds or less beside a `.heic`, `.heif`, `.jpg` or `.jpeg` of the same name is
skipped. A short clip you shot yourself and happened to name after a photograph
would be skipped too; `LIVE_PHOTO_MAX_SECONDS = 0` turns this off.

**The size floor is a blunt instrument.** Anything whose shorter side is under
`--min-edge` (500px by default) is not scored at all. It is aimed at icons, emoji,
memes and web thumbnails, and it will also catch legitimate work that happens to be
small: a heavily cropped frame, a scanned strip, a low-resolution archive from an
early digital camera. Nothing warns you which of the skipped files were which — the
count is all you get. Lower the floor, or pass `--min-edge 0`, if your library has
that kind of material in it.

**RAW files bypass the floor entirely.** Reading dimensions out of a RAW file costs more
than the check saves on a run that walks the whole library, so RAW is admitted
unchecked and only caught after decoding. In practice no camera writes one near the
floor, but a tiny RAW would still cost a full decode before being dropped.

**A raised floor deletes rows.** Raising `--min-edge` removes the newly-disqualified
photographs from the database, not just from the report, because a skipped file is
never revisited and a stale row would otherwise haunt every future report. Lowering
it again rescores them. Contrast this with hidden folders, whose rows survive.

---

## Video

**Resolution is the ceiling, and the score will not mention it.** A 1080p frame is
2.1 megapixels — fine for web and licensing, marginal for a print beyond 8x10. 4K
gives 8.3 MP. Against even a 12 MP RAW file, video frames start at a disadvantage no
scoring can fix. Pixel count is deliberately kept out of every score, so a video
frame can and will outrank a RAW on the strength of the picture alone; the
dimensions beside it are what tell you whether that matters. Clips under
`--min-edge` are dropped whole.

**`VIDEO_FRAME_PENALTY` is a judgment call, not a measurement.** The flat 6 points
stand for 8-bit depth, chroma subsampling, inter-frame compression and motion blur —
real deficits that a downscaled proxy hides from the models. Nobody has calibrated
that number against licensing outcomes; it is sized to half a verdict band. Set it
to 0 if you would rather judge frames on the picture alone; the next run applies it.

**No ffmpeg, no video.** The script says so and processes stills only rather than
failing.

**Very short clips give little to choose from.** A clip shorter than half the
sampling interval still yields a midpoint frame and a tail frame, but a two-second
clip has little more to offer than that.

---

## Reports

**Photographs that have moved or been deleted drop out of the report.** The
database records each file's path at scoring time, so the report checks whether
each file is still there. This is what makes hiding work on already-scored
photographs (README §11), and it means a report never lists pictures that are not
in your library. Their rows stay in the database, so moving a folder back restores
them with no rescore. Moved photographs return at the next scoring run, which recognizes
them in their new place.

**If the library is unreachable** — an unplugged drive, an unmounted share — that
check is skipped entirely and the report is built from the database alone, with a
note saying so. Better than reporting that your entire library has vanished.
Publishing is stricter: `photo_scout_ghost.py` refuses to publish until the library
can be reached, so a hidden folder can never reach the gallery that way.

---

## Tagging

**Tags live in the browser**, in `localStorage`. They are per browser and per
device: tags added on a laptop do not appear on a phone, and clearing site data
loses anything not exported. Press **Save tags** to download a copy as
`tags.json`. **Load tags** brings it back. Put it in the output directory if you want
the tags in the CSV files, and always after hiding photographs: until then they are
hidden only in that browser. Git ignores that file,
because it lists each photograph's full path, so back it up by copying it elsewhere.

This is deliberate — tags are one person's private annotations, and a database
would mean running a server.

---

## Hearts

Applies only if you deploy the optional heart service (`DEPLOY_hearts.md`).

**Identity is deliberately weak.** A visitor is a UUID in `localStorage`. Clearing
site data yields a fresh one and a second heart. That is the price of asking
nothing of visitors, and counts approximate *distinct browsers* rather than people.

**Counting is not tamper-proof.** A determined person with a script and a proxy
pool can inflate the numbers. Defending properly would mean CAPTCHAs or accounts,
which cost more in friction than the data is worth. What is stopped: accidental
double-counting, holding the button down, and casual gaming from one browser.

**A flood of likes shuts everyone out until it passes.** The service accepts 1,000
likes and unlikes an hour from all visitors together (`HEARTS_TOTAL_WRITE_LIMIT`), so
that a script can't fill the disk. While one is using them up, nobody else's likes
are saved. Counts already stored, and the gallery, are unaffected.

**Standard Caddy has no rate limiter** (the module needs a custom build), so the
per-IP layer described in `SPEC_hearts.md` §6.3 is absent on a Caddy deployment.
The service's own caps still apply: 60 writes an hour per voter, and 1,000 from
everybody together. The second is the one that holds against a script, which can
make up a new voter for every request.
A CDN rate-limiting rule on `/api/hearts*` is the easy way to add the missing layer.

---

## Publishing to Ghost

**Ghost has no built-in way to remove uploaded images that are no longer
referenced**, and its Admin API is upload-only — no list, no delete
([API reference](https://docs.ghost.org/admin-api)). This has been an open request
for years ([forum thread](https://forum.ghost.org/t/remove-old-unused-images/1197)).

Unused copies build up when a photograph leaves the shortlist or is hidden, when a
gallery moves to a bucket, and when an edited photograph is uploaded again: Ghost
gives the new upload a new name (`psc-<hash>-p-1.jpg`) and keeps the old one.

**`--ghost-cleanup` clears them on a self-hosted Ghost installed with Docker**
(README section 12). Its limits:

- It works through a script you run on the server, so it needs a shell there, as
  a user who can use Docker and change Ghost's content folder (or `sudo`), and
  Ghost's Docker layout, where the content folder is a folder on the
  server. Other kinds of install are not supported.
- What is in use is read when `list` runs. The script never moves anything uploaded
  after that, but if the posts change in between — a gallery moved back to Ghost,
  say — write the script again.
- It recognizes Photo Scout's uploads by name. A file you uploaded yourself named
  exactly like one, `psc-` then 16 hex digits then `-t` or `-p`, would be treated
  as one of them.
- Restoring an older version of a post from Ghost's history can bring back a
  reference to a moved image. `restore.sh` in the quarantine folder puts the files
  back.
- A CDN in front of Ghost can keep serving moved images from its cache until it is
  purged. `forget` keeps them on record until the site really answers "not found".
- The upload record does not note which Ghost site an upload went to. Publishing to
  more than one Ghost site from one computer, `forget` against one site also drops
  the other's uploads from the record, and the next publish there uploads them
  again — a duplicate, not a broken page.

**Ghost(Pro) gives no access to the server's files, so uploads there cannot be
removed at all.** Use `--s3-upload` from the start: images in a bucket can be listed
and removed with `--s3-delete`.

**Page access protects the page, not the photographs.** `--access`, like the
page's access setting in Ghost admin, keeps signed-out visitors from opening the
gallery, but Ghost serves every uploaded image to anyone with its address. A
member can pass on an image link or a saved copy, and nothing revokes it
afterward. The addresses are hard to stumble on but not secret: file names come
from a hash of each photograph's relative path, and the public heart counts
list the IDs of hearted photographs. To gate the images themselves, host them
in a bucket with `--s3-upload` behind the image Worker. See
[Members-only galleries](README.md#members-only-galleries).

**With `--s3-upload`, access to the photographs follows Ghost within the hour,
not instantly.** A visitor's pass lasts an hour, so a member who cancels, or a
gallery restricted after a visit began, keeps working for that visitor until the
pass runs out. `PASS_TTL` in the Worker shortens it, at the cost of asking Ghost
more often. A member can still save or screenshot what they are allowed to see.

**The image Worker limits how often one address can make it ask Ghost**, to 60 times
a minute, so that made-up gallery names can't be used to load your site. The count is
kept per running copy of the Worker, so it slows a flood rather than stopping it; a
Cloudflare rate-limiting rule on `/psc-img/*` is the firmer answer.

**The image Worker counts every photograph.** Cloudflare bills a Worker request
whether or not the image came from its cache, so the free plan's 100,000 requests
a day covers roughly a thousand gallery visits. Past that, photographs stop
loading until the next day unless the account is on the paid plan.

**Images no longer used stay in the bucket until you remove them.** A photograph
that leaves the shortlist, is hidden or is edited leaves its old file behind, and the
run says how many there are. `--s3-delete` removes them, one gallery at a time. It
never touches another gallery's folder, so the folder of a gallery deleted from
Ghost is yours to remove in the bucket. `--list-galleries` finds them.

**A gallery's bucket folder can have a different name from its page.** This happens after a
rename, or when a new gallery takes a renamed one's old address. The gallery itself is
unaffected. Someone who opens a single image's address directly may be told it is for members,
even if the gallery is public.

**Duplicating a gallery page with Ghost's own Duplicate option doesn't copy its images.** Both
pages show the same ones, so a public duplicate of a members-only gallery makes its photographs
public. To make a second gallery, publish it with Photo Scout under a new `--slug`, which gives
it its own images.

**Two separate Ghost websites should not share a bucket folder.** `--s3-delete` checks only the
website it is publishing to, so it could remove images the other one uses. Give each its own,
such as `my-bucket/example-com` and `my-bucket/example-org`.

**A gallery is recognized by what Ghost and this computer know of it.** One with its images in
Ghost, last published from another computer, cannot be matched to its
old address after a rename. Publish it with its new slug.

**`--s3-delete delete` and `force` can't be undone.** They erase every version of a
file at once. `soft` can be undone only where the bucket keeps versions, and only
until its lifecycle rule erases them; on a bucket that keeps none, `soft` is
permanent too. With `--yes`, none of them ask first.

**Removing files takes effect at once.** A visitor who opened the gallery before you
republished may see a broken image for an edited or removed photograph until they
reload, unless Cloudflare still has a copy cached.

**The published page is a draft by default.** Pass `--status published`, or publish
it from Ghost admin.

**`--show-hidden` shows hidden photographs to anyone who can open the page.** Their images also
stay on the server until cleared, and those stored in Ghost open by direct link whatever the
page's access. Without the flag they are never published. README section 12 has the steps.

**`--all-photos` can put thousands of photographs on one page.** Images load as the page
scrolls, but the list of photographs loads at once, and the flat view builds a card for each,
which takes a few seconds on a slow phone. The folder view stays quick. With `--s3-upload`, each
image shown is a Worker request (see above). Taking the photographs off again usually leaves more
than half the gallery's files unused, which `--s3-delete soft` refuses to remove.

**Near-duplicates are not published**, with `--all-photos` or without. The Ghost page has
duplicate groups already collapsed, unlike the local report where you can reveal
them.

---

## Project

**CI covers Linux and Windows, on the CPU.** GitHub Actions runs every suite in
`tests/` on each push and pull request, and weekly, on Ubuntu and Windows with
Python 3.12, alongside lint, security scanning and a dependency audit. macOS and
CUDA are tested only by people running the suites on their own machines. See
`CONTRIBUTING.md`.

**Model weights are downloaded at first run and carry their own licenses** — CLIP
from OpenAI, the LAION-Aesthetic head from LAION, MUSIQ from Google Research
(Apache 2.0). The MIT License covers this project's code, not those, and
`musiq.py` stays under Apache 2.0 as a port of Google's code. Check their terms
before commercial use.

**First run needs a network connection** for roughly 2 GB of model downloads.
Everything after that is fully offline.

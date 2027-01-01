# Contributing to Photo Scout

Contributions are welcome: patches, documentation, and bug reports alike.

Field reports are particularly valuable. Photo Scout has a large set
of tests, but a test library is a model of a real one, and models have edges. RAW
files from a camera the project has not met, a folder structure nobody anticipated,
an archive an order of magnitude larger than the ones it was built against — those
are the conditions that turn up the interesting faults, and they are hard to
manufacture.

By contributing you agree that your work is licensed under the **MIT License**,
the same as the rest of the project. The one exception is `musiq.py`, a port of
Google Research's MUSIQ: changes to it are under the Apache License 2.0, like the
rest of that file.

---

## The one rule with no exceptions

**The photo library is read-only.** No feature may write, move or delete anything
inside `--root`. Not a cache, not a sidecar file, not a thumbnail.

This is not a style preference. People point this tool at decades of irreplaceable
work, and the promise that it cannot touch that work is the reason they are willing
to. It covers the output folder too: `--out` may not overlap the library, and
`--reset` removes only the files named in `OUTPUT_DIRS` and `OUTPUT_FILES`, so a new
output file has to be added there. `tests/_selftest_readonly.py` proves it: it SHA-256 fingerprints every file in
a test library — contents, size, modification time, and the shape of the tree —
before and after a full pipeline run, and asserts byte-for-byte identity. Do not
weaken that test to make a feature fit.

---

## Prove it, don't assert it

Every behavior worth relying on has a test that demonstrates it, and the tests are
deliberately adversarial rather than confirmatory.

Some examples of what that means here:

- The date-sorting fixture gives every photograph in a folder the same date but a
  different time, **written in the opposite order to the file names**, so a sort
  that stopped at the day cannot accidentally look correct.
- The heart-service test greps the raw database file for the visitor tokens it sent,
  to prove none were stored.
- The resolution test first *demonstrates the failure mode* — the same photograph
  measured at two native sizes produces wildly different Laplacian variance — and
  only then asserts that the pipeline is immune to it. An invariant is more
  convincing next to the bug it prevents.
- The browser tests drive a real Chromium. Several genuine bugs were caught only
  because a test clicked something rather than inspecting the generated HTML —
  including one where the lightbox opened the wrong photograph after sorting,
  because it walked a list captured at page load rather than the live DOM.

When you fix a bug, add the test that would have caught it, then **check the test
fails without your fix**. A regression test that passes against the broken code is
worse than none, because it looks like protection.

---

## Running the tests

The suites live in `tests/`. Each is a standalone script rather than a pytest
module: run it directly and it prints `PASS` or `FAIL` per check and exits non-zero
if anything failed. They import the scripts from the repository root, so run them
from anywhere — the path is resolved from the file's own location. Scratch files
go in a `photo-scout-tests` folder in the system's temp folder (`%TEMP%` on
Windows, `/tmp` elsewhere), and each suite removes its own when it finishes.

`tests/_shared.py` has what they share: `check()`, a stand-in for the models, and `Bench`, a small
library to scan and publish to a pretend Ghost. Start a new suite from those, and add to the suite
that covers the area before making another.

All of them, before opening a pull request, on Windows, macOS or Linux:

```bash
python tests/run_all.py                    # or only some: run_all.py tags ghost
```

It prints one line per suite, and puts each suite's full output in `test-logs/`.
What a suite needs but cannot find is named, with how to install it, and only the
checks that need it are skipped. To run everything:

```bash
pip install -r requirements.txt -r requirements-s3.txt -r hearts/requirements.txt
pip install playwright
python -m playwright install chromium      # and ffmpeg and node on PATH
```

Two things to know when writing a test, because GitHub runs them on Windows too:
Windows cannot delete or rename a file that is still open, so close databases and
images; and say `encoding="utf-8"` when reading or writing text.

| Suite | Covers |
|---|---|
| `_selftest.py` | Walking, dedup, the database, reports, scoring math, the sharpness check |
| `_selftest_readonly.py` | Proves the photo library is never modified |
| `_selftest_video.py` | ffmpeg sampling, timestamp accuracy, still extraction, HEIC/HEIF/AVIF stills, Live Photo clips |
| `_selftest_clip.py` | CLIP API compatibility across transformers versions |
| `_selftest_lightbox.py` | Preview rendering and the overlay |
| `_selftest_meta.py` | EXIF dates and times, folder names, search, sorting |
| `_selftest_strongtop.py` | The `--strong-top` report beside the full one, from a shared database |
| `_selftest_hidden.py` | `hide_from_photo_scout` folders |
| `_selftest_groups.py` | Which look-alikes count as near-duplicates |
| `_selftest_moves.py` | Renamed photographs, moved libraries, and ids that two libraries cannot share |
| `_selftest_parallel.py` | Several photographs at a time give the same results as one, and one run at a time for each output folder |
| `_selftest_hide.py` | The hide box on a card: the page, the CSV files, publishing, and nothing coming back unasked |
| `_selftest_ghost_flags.py` | `--all-photos` and `--show-hidden` on Ghost: what a page has with and without them, the warning, and bringing hide choices home |
| `_selftest_minsize.py` | The size floor, and that resolution never moves a score |
| `_selftest_musiq.py` | The MUSIQ port: its preprocessing, and the real model's scores when its checkpoint is cached |
| `_selftest_tags.py` | Tag markup, validation, XSS resistance, and the tag UI in a real browser |
| `_selftest_ghost.py` | The Ghost publisher against a mock Admin API |
| `_selftest_ghost_cleanup.py` | `--ghost-cleanup`: the quarantine and restore scripts, run against a pretend Ghost content folder |
| `_selftest_hearts.py` | The heart service: API, abuse handling, persistence |
| `_selftest_hearts_browser.py` | Heart buttons in a browser, including with the service down |
| `_selftest_folders.py` | Folder grouping, the index and its mosaics, and navigating in a browser |
| `_selftest_local_folders.py` | The same index in the local report, built on demand as folders open |
| `_selftest_worker.py` | The optional link-preview Worker, run under Node against real pages |
| `_selftest_image_worker.py` | The image Worker: every refusal, the pass, Ghost's say, the cache, request signing, and a gallery in a browser |
| `_selftest_s3.py` | `--s3-upload` against a pretend S3 service: names, headers, republishing, bucket rules, `--s3-check`, and `--s3-delete` in each mode, with its confirmation |
| `_selftest_a11y.py` | WCAG 2.2 AA on both pages: names, roles, focus, contrast, target size |
| `_selftest_slideshow.py` | The slideshow on both pages, including on a touchscreen |
| `_selftest_security.py` | Escaping in the report and the CSV, which file formats are opened, the plaintext-HTTP and redirect refusals, model checksums, heart service limits |

The browser suites are the slowest. They are also the ones that have caught the most.

The leading underscore keeps pytest from collecting them: they execute at import
rather than defining test functions, so a bare `pytest` run would do something
surprising.

---

## Security

Found a vulnerability? Do not open a public issue. SECURITY.md says what is in
scope and where to send it.

`.github/workflows/ci.yml` runs Ruff, Bandit, `pip-audit` and every test suite (on
Linux and on Windows) on each push, and again weekly so a newly published advisory
still turns up. `pip-audit` checks both what an install resolves to and the version
floors themselves.
Run them locally before opening a pull request:

```bash
pip install ruff bandit pip-audit
ruff check --select E9,F63,F7,F82 .
bandit -r . -x ./tests --skip B101,B404,B603,B607
pip-audit --strict --ignore-vuln CVE-2026-137940 -r requirements.txt
```

Where a Bandit finding is a false positive, the line carries `# nosec BXXX` with
the reason above it. Add one only when you can write that reason honestly.

Two rules for patches:

- **Anything that reaches a browser gets escaped.** File names, folder names and
  tags all originate outside the program. Markup goes through `html.escape`;
  data embedded in a `<script>` block goes through `script_json`; the JavaScript
  sets `textContent`, and `innerHTML` only ever
  takes fixed strings. The page itself is filled in by `fill_template`, in one
  pass: never with a chain of `.replace()`, which would search names already
  written in.
- **A credential never travels in the clear and never lands in a log.** The
  Admin API key and the heart admin token come from the environment or a flag,
  and only the length of a key is ever printed. Requests that carry one go through
  `open_signed`, which will not follow a redirect to another site.

---

## Things that will surprise you

**The slideshow runs at a patched speed under test.** `_selftest_slideshow.py`
rewrites `SLIDE_MS`, `SLIDE_PRESETS` and `IDLE_MS` in the generated page before
loading it, and asserts that it found all three. Rename any of them and the
suite fails loudly rather than sitting through eight seconds a frame. The speed
button's labels are checked on an unpatched copy, so they read the real presets.

**A folder's link is spelled in two places.** The gallery spells it in
`photo_scout_ghost.py`, and `worker/preview.js` spells it again to resolve a
link it is given, since the Worker runs before any of the page's JavaScript
does. Change one and the other has to follow, or a link the gallery hands out
previews as nothing. `_selftest_worker.py` catches that by clicking every
folder in a browser and comparing what the page produces with what the Worker
resolves.

**The scoring defaults are placeholders.** `AESTHETIC_RANGE_LAION`,
`AESTHETIC_RANGE_MUSIQ` and the band cutoffs get replaced automatically by
calibration on first run. If you are comparing scores
across machines, compare calibrated ones or you are comparing nothing.

---

## Style

Plain Python, no framework, standard library wherever it is reasonable. The heart
service uses Flask because that is genuinely simpler than hand-rolling one; the
Ghost client mints its own JWTs rather than adding a dependency for thirty lines of
HMAC. Keep that balance unless a dependency really pays for itself.

**Accessibility is a requirement, not a polish pass.** Both pages are held to
WCAG 2.2 Level AA and `tests/_selftest_a11y.py` measures it in a browser rather
than grepping for attributes. Two rules cover most of it: anything clickable is
a `<button>` or a link, never a `<div>` or an `<img>` with a click handler; and
anything that opens, closes or changes state moves focus somewhere sensible and
says what it did. A new control needs a name a screen reader can read - its own
text, or an `aria-label`. A `title` is a tooltip, not a name.

**Comments explain why, not what.** This code is read far more often than it is
written, frequently by people who are not professional developers. A comment that
records the reasoning behind a non-obvious choice, or names the bug a line exists to
prevent, earns its place:

```python
# 64-bit hashes overflow SQLite's signed INTEGER, so they are stored as hex text.
```

A comment that restates the syntax does not.

**Errors should say what to do next.** When something fails, the message should name
the cause and the fix. The heart service, for instance, catches the "cannot open
database" error that a root-owned Docker volume produces and prints the exact
`chown` command, rather than a traceback repeated every two seconds.

---

## Reporting a bug

Useful reports include:

- what you ran, verbatim, with any secrets masked
- what happened, including the full error
- your platform, Python version, and whether you are on GPU or CPU
- roughly how large the library is, and what file formats are in it

If it involves the report page, the browser matters too. If it involves RAW
decoding, the camera model does.

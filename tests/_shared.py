"""
What the suites have in common: counting checks, a stand-in for the models, and
a small library to scan and publish. Not a suite itself.

Importing it puts the repository root on sys.path, so the scripts can be
imported from there.
"""
import contextlib
import csv
import io
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_failed = []


def check(label, cond, extra=""):
    if not cond:
        _failed.append(label)
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  {extra}" if extra else ""))


def flat(text):
    """Text with its line breaks and spacing evened out, to look for a sentence in."""
    return " ".join(text.split())


def finish(done="ALL CHECKS PASSED"):
    """End the suite, saying how it went."""
    print("\n" + ("SOME CHECKS FAILED" if _failed else done))
    sys.exit(1 if _failed else 0)


def scorer(laion, musiq, subject=95.0):
    """
    A stand-in for ps.Scorer. laion and musiq are numbers, or functions of how
    many images it has scored, counting from 1.
    """
    import photo_scout as ps

    class FakeScorer:
        def __init__(self, *a, **k):
            self.n = 0

        def score(self, img, detail=None):
            self.n += 1
            return {"laion_raw": float(laion(self.n) if callable(laion) else laion),
                    "musiq_raw": float(musiq(self.n) if callable(musiq) else musiq),
                    "subject_score": subject, "subject_label": ps.PRIMARY_PROMPTS[0][1],
                    "subject_tier": "primary"}
    return FakeScorer


def save_photo(rng, path, size=(800, 560)):
    """A made-up photograph: soft blocks of random color."""
    import numpy as np
    from PIL import Image
    Image.fromarray(rng.integers(0, 255, (10, 15, 3), dtype=np.uint8)) \
         .resize(size, Image.BICUBIC).save(path, "JPEG", quality=90)


def rating_buttons(page, attr, showing, by_rating, what=""):
    """
    Work the rating buttons of a page with all four, as a visitor would. showing()
    gives the photographs on view; by_rating is what each rating should show.
    """
    def lit():
        on = page.eval_on_selector_all(f"button[{attr}]", "(e, a) => e.map(b => [b.getAttribute(a),"
                                       " b.classList.contains('on'), b.getAttribute('aria-pressed')])", attr)
        check(f"the buttons say what they show{what}", all(p == str(o).lower() for _, o, p in on), str(on))
        return [name for name, o, _ in on if o]

    top, strong, maybe, low = "TOP PICK", "STRONG", "MAYBE", "LOW"
    for click, want in ((maybe, [maybe]), (low, [maybe, low]), (maybe, [low]), (low, []),
                        (top, [top]), (strong, [top, strong]), (low, [top, strong, low]),
                        (maybe, []), (strong, [strong]), (low, [strong, low]), ("all", [])):
        page.click(f'button[{attr}="{click}"]')
        page.wait_for_timeout(120)
        photos = sorted(n for r in (want or by_rating) for n in by_rating[r])
        now, seen = lit(), sorted(showing())
        check(f"clicking {click} leaves {' + '.join(want) or 'All'}{what}",
              now == (want or ["all"]) and seen == photos, f"{now} {len(seen)} of {len(photos)}")


FLOORS = ("TOP_PICK_MIN_AESTHETIC_LAION", "STRONG_MIN_AESTHETIC_LAION",
          "TOP_PICK_MIN_AESTHETIC_MUSIQ", "STRONG_MIN_AESTHETIC_MUSIQ")


class Bench:
    """
    A small library, scans of it, and a Ghost that keeps the pages it is sent.

    folders has one entry per photograph. The first photograph also gets
    `copies` copies beside it. With all_top every photograph is a TOP PICK, for
    suites that are not about the scores.
    """

    def __init__(self, base, folders, scores, copies=0, seed=77, all_top=False):
        import numpy as np
        import photo_scout as ps
        import photo_scout_ghost as pg
        self.ps, self.pg, self.base = ps, pg, base
        self.lib, self.out = base / "lib", base / "out"
        self.pages, self.uploads = [], 0
        rng = np.random.default_rng(seed)
        for i, name in enumerate(folders):
            folder = self.lib / name
            folder.mkdir(parents=True, exist_ok=True)
            save_photo(rng, folder / f"DSC_{i:04d}.JPG")
        first = self.lib / folders[0]
        for n in range(1, copies + 1):
            shutil.copy(first / "DSC_0000.JPG", first / f"COPY_{n}.JPG")
        self.settings = {name: None if all_top else getattr(ps, name) for name in FLOORS}
        self.bands = ([(0.0, "TOP PICK"), (-1.0, "STRONG"), (-2.0, "MAYBE"), (-3.0, "LOW")]
                      if all_top else ps.SHIPPED["VERDICT_BANDS"])
        self.scores = scores

    @contextlib.contextmanager
    def _in_place(self):
        """This bench's scorer, cutoffs and Ghost, put back afterward so benches don't mix."""
        ps, pg, bench = self.ps, self.pg, self

        class FakeGhost:
            def __init__(self, *a, **k): pass
            def upload_image(self, *a, **k):
                bench.uploads += 1
                return f"/content/images/2026/12/x{bench.uploads}.jpg"
            def find_page(self, slug): return ({"id": "1", "slug": slug, "status": "published",
                                               "lexical": bench.pages[-1]} if bench.pages else None)
            def post_at(self, slug): return False
            def _keep(self, body, status):
                bench.pages.append(body)
                return {"id": "1", "slug": "photos", "status": status, "visibility": "public"}
            def create_page(self, slug, title, lexical, status, *a): return self._keep(lexical, status)
            def update_page(self, was, title, lexical, status, *a): return self._keep(lexical, status)

        new = [(ps, "Scorer", self.scores), (ps, "DEFAULT_OUT_DIR", self.out),
               (pg, "GhostClient", FakeGhost),
               # Asking before publishing has its own suite, galleries.
               (pg, "ASK_TO_PUBLISH", False), *((ps, k, v) for k, v in self.settings.items())]
        old = [(where, k, getattr(where, k)) for where, k, _ in new]
        bands = ps.SHIPPED["VERDICT_BANDS"]
        try:
            for where, k, v in new:
                setattr(where, k, v)
            ps.SHIPPED["VERDICT_BANDS"] = self.bands
            yield
        finally:
            for where, k, v in old:
                setattr(where, k, v)
            ps.SHIPPED["VERDICT_BANDS"] = bands

    def scout(self, *a):
        """Run photo_scout.py; returns its log."""
        buf = io.StringIO()
        with self._in_place(), contextlib.redirect_stdout(buf):
            rc = self.ps.main(["--root", str(self.lib), "--no-calibrate", *a])
        assert rc == 0, buf.getvalue()[-800:]
        return buf.getvalue()

    def table(self, name="report.csv"):
        with open(self.out / name, encoding="utf-8-sig", newline="") as fh:
            return {r["filename"]: r for r in csv.DictReader(fh)}

    def save_tags(self, tags):
        (self.out / "tags.json").write_text(json.dumps(tags), encoding="utf-8")

    def publish(self, *a, answer=None):
        """
        Run photo_scout_ghost.py; returns its exit code, its log, and the page it
        sent, if any. answer is typed at every question; without it nobody is there.
        """
        pg, buf, n = self.pg, io.StringIO(), len(self.pages)
        real = pg.interactive
        if answer is not None:
            pg.interactive = lambda: True
            pg.input = lambda q: answer
        try:
            with self._in_place(), contextlib.redirect_stdout(buf):
                rc = pg.main(["--site", "https://example.com", "--out", str(self.out), "--manifest",
                              str(self.base / "m.sqlite3"), "--key", "a" * 24 + ":" + "b" * 64,
                              "--slug", "photos",
                              *(() if "--status" in a else ("--status", "published")), *a])
        finally:
            pg.interactive = real
            if answer is not None:
                del pg.input
        return rc, buf.getvalue(), (self.pages[-1] if len(self.pages) > n else None)

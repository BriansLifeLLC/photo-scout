"""
Which gallery is which: replacing, renaming and deleting pages in Ghost.

Checked here: that a page is never replaced without a yes, and never at all if
Photo Scout did not make it; that it is settled before anything is uploaded and
looked at again before saving; that a gallery renamed in Ghost is recognized,
keeps its bucket folder and carries its visitors' tags along; that a deleted
one is told apart from a renamed one, and can be published again; that a page
ID changed by a restore is put right; that --s3-delete spares images another
page shows; and what --list-galleries says.

The pretend Ghost keeps whole pages, so they can be renamed, deleted, copied and
restored as in its admin. The pretend bucket is a dictionary; the S3 requests
themselves are the s3 suite's.
"""
import contextlib
import copy
import io
import json
import shutil
import sqlite3
import time

from _shared import Bench, check, finish, flat, scorer  # noqa: E402
import _tools                                     # noqa: E402
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("galleries")
import photo_scout_galleries as gal               # noqa: E402
import photo_scout_ghost as pg                    # noqa: E402
import photo_scout_s3 as s3                       # noqa: E402

bench = Bench(SCRATCH / "g", ["Wyoming"] * 2 + ["Arches"], scorer(6.0, 5.0), all_top=True)
bench.scout()
OUT, DB = bench.out, SCRATCH / "publish.sqlite3"
FILES = 6                                         # three photographs, thumbnail and preview
KEY = "a" * 24 + ":" + "b" * 64


class Ghost:
    """The site. One for the whole suite, whatever client is asking."""
    pages, posts, uploads, serial, calls = {}, {}, 0, 0, []
    down, on_upload = set(), None

    def __init__(self, *a, **k): pass

    def _say(self, what):
        Ghost.calls.append(what)
        if what in Ghost.down:
            raise pg.GhostError(f"GET {what} -> HTTP 500\nserver error")

    def upload_image(self, *a, **k):
        Ghost.uploads += 1
        hook, Ghost.on_upload = Ghost.on_upload, None
        if hook:
            hook()
        return f"/content/images/2026/12/psc-{Ghost.uploads:016x}-t.jpg"

    def find_page(self, slug):
        self._say("find")
        return copy.deepcopy(next((p for p in Ghost.pages.values() if p["slug"] == slug), None))

    def get_page(self, page_id):
        self._say("get")
        return copy.deepcopy(Ghost.pages.get(page_id))

    def post_at(self, slug):
        return any(p["slug"] == slug for p in Ghost.posts.values())

    def browse_all(self, kind):
        self._say("browse")
        return copy.deepcopy(list(getattr(Ghost, kind).values()))

    def list_tiers(self): return []

    @staticmethod
    def make(slug, title="", lexical="", status="published", visibility="public"):
        Ghost.serial += 1
        page = {"id": f"{Ghost.serial:024x}", "slug": slug, "title": title, "lexical": lexical,
                "status": status, "visibility": visibility,
                "updated_at": f"2026-12-27T22:33:{Ghost.serial % 60:02d}.000Z"}
        Ghost.pages[page["id"]] = page
        return page

    def create_page(self, slug, title, lexical, status, description="", access=None):
        return dict(Ghost.make(slug, title, lexical, status, (access or {}).get("visibility", "public")))

    def update_page(self, was, title, lexical, status, description="", access=None):
        page = Ghost.pages[was["id"]]
        assert was["updated_at"] == page["updated_at"], "stale updated_at"
        Ghost.serial += 1
        page.update(title=title, lexical=lexical, status=status, **(access or {}),
                    updated_at=f"2026-12-28T10:00:{Ghost.serial % 60:02d}.000Z")
        return dict(page)


class Store:
    """The bucket: what the publisher asks of S3Store, over a dictionary."""
    files, provider, broken = {}, "aws", False

    def __init__(self, bucket, folder, profile=None, endpoint=None, provider=None):
        self.bucket, self.folder = bucket, folder
        self.endpoint = endpoint or "https://s3.us-east-1.amazonaws.com"
        self.provider = s3.detect_provider(self.endpoint, provider)
        self.describe = f"{s3.PROVIDER_NAMES[self.provider]}, bucket {bucket}"

    def list_objects(self, prefix):
        if Store.broken:
            raise s3.S3Error("listing failed - AccessDenied")
        return {k: v for k, v in Store.files.items() if k.startswith(prefix)}

    def list_keys(self, prefix): return set(self.list_objects(prefix))
    def lifecycle_warnings(self): return [], None
    def put_image(self, key, path): Store.files[key] = (path.stat().st_size, None)
    def behavior(self): return {"versions": "off", "days": None, "error": None, "scope": ""}

    def delete_many(self, keys):
        for k in keys:
            Store.files.pop(k)
        return keys, []


pg.GhostClient, s3.S3Store = Ghost, Store


def run(*a, answers=None):
    """Exit code and log. answers are typed in turn; without any, nobody is there."""
    asked, buf = list(answers or []), io.StringIO()
    pg.interactive = lambda: answers is not None
    pg.input = lambda q: (buf.write(q + "\n"), asked.pop(0) if asked else "")[1]
    with bench._in_place():
        pg.GhostClient, keep = Ghost, pg.ASK_TO_PUBLISH
        pg.ASK_TO_PUBLISH = True
        try:
            with contextlib.redirect_stdout(buf):
                rc = pg.main(["--out", str(OUT), "--manifest", str(DB), *a])
        finally:
            pg.ASK_TO_PUBLISH = keep
    return rc, buf.getvalue()


SITE = ("--site", "https://example.com", "--key", KEY)
BUCKET = ("--s3-upload", "my-gallery/photo-scout")


def publish(slug, *a, answers=None, live=True, asks=False):
    """A new gallery is given its yes, unless the check is about being asked."""
    if answers is None and not asks and not at(slug) and "--yes" not in a:
        a = (*a, "--yes")
    return run(*SITE, "--slug", slug, *(("--status", "published") if live else ()), *a, answers=answers)


def at(slug):
    return next((p for p in Ghost.pages.values() if p["slug"] == slug), None)


def markup(slug):
    return gal.card(at(slug))


def rename(old, new):
    page = at(old)
    page["slug"], page["updated_at"] = new, "2026-12-29T09:00:00.000Z"


def records():
    conn = sqlite3.connect(DB)
    conn.row_factory = sqlite3.Row
    try:
        return {r["slug"]: dict(r) for r in conn.execute("SELECT * FROM galleries")}
    finally:
        conn.close()


opened = []                                       # every connection the publisher makes to its records


class Watched(pg.Manifest):
    def __init__(self, path):
        super().__init__(path)
        opened.append(self.conn)


pg.Manifest = Watched


def left_open():
    """How many of them are still open."""
    n = 0
    for conn in opened:
        try:
            conn.execute("SELECT 1")
            n += 1
        except sqlite3.ProgrammingError:
            pass
    return n


def reset():
    Ghost.pages, Ghost.posts, Store.files, Ghost.down = {}, {}, {}, set()
    DB.unlink(missing_ok=True)


def folders():
    return {k.split("/")[1] for k in Store.files}


print("=== a new gallery ===")
for how, kw in (("no", {"answers": ["n"]}), ("Enter", {"answers": [""]}), ("nobody there", {"asks": True})):
    rc, log = publish("photos", *BUCKET, **kw)
    check(f"{how}: nothing is published or uploaded", rc == 1 and not Ghost.pages and not Store.files
          and "Nothing was published" in log, log[-300:])
check("it says where it is going, and what will be sent", "NEW GALLERY   https://example.com/photos/" in log
      and "Now       nothing at this address" in log and "New       3 photos, published, open to everyone" in log
      and "Upload    6 images, about " in log and "to my-gallery/photo-scout/photos" in log
      and "Publish this gallery?" in log, log)
rc, log = publish("photos", answers=["y"])
check("yes publishes it, asking once", rc == 0 and at("photos") and log.count("[y/N]") == 1
      and "Upload    6 images" in log and "to Ghost" in log, log[-300:])

print("\n=== replacing a gallery ===")
first = copy.deepcopy(at("photos"))
check("its page ID is recorded", records()["photos"]["page_id"] == first["id"])
n = Ghost.uploads
for how, kw in (("no", {"answers": ["n"]}), ("Enter", {"answers": [""]}), ("nobody there", {})):
    rc, log = publish("photos", **kw)
    check(f"{how}: stopped, and the page is as it was", rc == 1 and at("photos") == first, log[-300:])
check("and nothing was uploaded", Ghost.uploads == n)
check("it says what is there now, and what will be", "UPDATE GALLERY   https://example.com/photos/" in log
      and "Now       3 photos, published, open to everyone" in log and "Last changed December" in log
      and "New       3 photos, published, open to everyone" in log
      and "Upload    nothing new: all 6 images are already in Ghost" in log and "Update this gallery?" in log, log)
check("with nothing to look out for, no more than that", "  ! " not in log and "bucket" not in log)
rc, log = publish("photos", answers=["y"])
check("yes: replaced, on the same page", rc == 0 and at("photos")["id"] == first["id"]
      and at("photos")["updated_at"] != first["updated_at"])
rc, log = publish("photos", "--yes")
check("--yes answers in advance", rc == 0 and "  UPDATED   https://example.com/photos/" in log)
rc, log = publish("photos", live=False, answers=["n"])
check("the default status would take a live page offline, and it says so",
      "! Goes OFFLINE: it becomes a draft" in log and at("photos")["status"] == "published")
rc, log = publish("photos", answers=["n"])
check("said only when it would", "OFFLINE" not in log)

print("\n=== a page Photo Scout did not make ===")
ABOUT = json.dumps({"root": {"children": [{"type": "paragraph", "children": [
    {"type": "text", "text": 'My class="psc-wrap" is a phrase, not a gallery'}]}]}})
Ghost.make("about", "About me", ABOUT)
Ghost.make("empty", "Empty", None)
for slug in ("about", "empty"):
    before = copy.deepcopy(at(slug))
    for how, a, kw in (("--yes", ["--yes"], {}), ("y", [], {"answers": ["y", "y"]}),
                       ("nobody there", [], {}), ("--new-gallery", ["--new-gallery", "--yes"], {})):
        rc, log = publish(slug, *a, **kw)
        check(f"/{slug}/ with {how}: never replaced", rc == 1 and at(slug) == before, log[-300:])
check("and nothing was uploaded for it", Ghost.uploads == n)
rc, log = publish("about", "--yes")
check("it says why, and what to do", "a page Photo Scout did not make (About me)" in log
      and "not even with --yes" in log and "another --slug" in log)

print("\n=== a dry run ===")
rc, log = run(*SITE, "--slug", "photos", "--dry-run")
check("says a gallery is there, without asking", rc == 0 and "Now       3 photos" in log
      and "Publishing would ask before updating it" in log and "[y/N]" not in log, log)
rc, log = run(*SITE, "--slug", "about", "--dry-run")
check("says it would stop at another page", rc == 0 and "publishing would stop" in log)
rc, log = run("--site", "https://example.com", "--slug", "photos", "--dry-run")
check("without a key, says it did not look", rc == 0 and "not checked: that needs the key" in log)
Ghost.calls = []
rc, log = run("--site", "http://example.com", "--key", KEY, "--dry-run")
check("never sends the key over plain http", rc == 0 and not Ghost.calls)
Ghost.down = {"find"}
rc, log = run(*SITE, "--slug", "photos", "--dry-run")
check("a site that does not answer does not stop it", rc == 0 and "could not check /photos/" in log
      and "New       3 photos" in log)
Ghost.down = set()

print("\n=== looking again before saving ===")
reset()


def during(slug, hook, *a, **kw):
    DB.unlink(missing_ok=True)                    # so there is something to upload
    Ghost.on_upload = hook
    return publish(slug, *a, **kw)


publish("photos")
rc, log = during("photos", lambda: at("photos").update(updated_at="2026-12-30T00:00:00.000Z", title="Edited"),
                 answers=["y", "n"])
check("changed during the uploads: asked again, and no keeps it", rc == 1
      and "changed while the images were uploading" in log and at("photos")["title"] == "Edited", log[-400:])
rc, log = during("photos", lambda: at("photos").update(updated_at="2026-12-30T00:00:01.000Z"),
                 answers=["y", "y"])
check("yes replaces it", rc == 0)
rc, log = during("photos", lambda: rename("photos", "elsewhere"), "--yes")
check("renamed during the uploads: stopped, no second page", rc == 1 and not at("photos")
      and "renamed, deleted or replaced while" in log and len(Ghost.pages) == 1, log[-300:])
rc, log = during("fresh", lambda: Ghost.make("fresh", "Someone else's", ABOUT), "--yes")
check("another page appearing there is not replaced", rc == 1 and at("fresh")["lexical"] == ABOUT)

print("\n=== renamed in Ghost ===")
reset()
rc, log = publish("utah", *BUCKET)
check("published to a folder named after the slug", rc == 0 and folders() == {"utah"}
      and len(Store.files) == FILES, log[-300:])
page_id = at("utah")["id"]
rename("utah", "utah-2026")
rc, log = publish("utah", *BUCKET, "--yes")
check("nobody there: stopped even with --yes, naming both ways on", rc == 1
      and "RENAMED GALLERY   https://example.com/utah-2026/" in log and "--slug utah-2026 updates" in log
      and "--slug utah --new-gallery" in log and len(Ghost.pages) == 1, log[-500:])
for answer in ("", "3", "y"):
    rc, log = publish("utah", *BUCKET, answers=[answer])
    check(f"{answer!r} stops", rc == 1 and len(Ghost.pages) == 1)
check("and the records wait for a publish", set(records()) == {"utah"})
rc, log = run(*SITE, "--slug", "utah", *BUCKET, "--dry-run")
check("a dry run tells you", rc == 0 and "Was at /utah/ when last published" in log
      and "whether to update this gallery or make a new one" in log and set(records()) == {"utah"})
rc, log = publish("utah", *BUCKET, answers=["1"])
check("1 updates the renamed page", rc == 0 and at("utah-2026")["id"] == page_id
      and len(Ghost.pages) == 1 and "  UPDATED   https://example.com/utah-2026/" in log, log[-300:])
check("asking only once", log.count("[y/N]") == 0 and log.count("Which?") == 1)
check("nothing is uploaded again", "0 uploaded, 6 already in the bucket" in log and folders() == {"utah"})
check("the page still names its folder", 'data-psc-gallery="utah"' in markup("utah-2026")
      and 'data-pass="/psc-img/utah/_pass"' in markup("utah-2026"))
check("and its old address, for tags", 'data-psc-was="utah"' in markup("utah-2026"))
check("the record has the new slug", set(records()) == {"utah-2026"}
      and records()["utah-2026"]["dest"].endswith("|utah"))
rc, log = publish("utah-2026", *BUCKET, "--yes")
check("the next publish is an ordinary one", rc == 0 and "renamed" not in log
      and 'data-psc-was="utah"' in markup("utah-2026") and folders() == {"utah"}, log[-300:])

rename("utah-2026", "southwest")
rc, log = publish("southwest", *BUCKET, "--yes")
check("using the new slug straight away works too", rc == 0 and folders() == {"utah"}
      and set(records()) == {"southwest"}, str(records()))
check("with every earlier address kept", set(gal.earlier_slugs(markup("southwest"))) == {"utah", "utah-2026"})

rename("southwest", "utah")
rc, log = publish("utah", *BUCKET, answers=["y"])
check("renamed back: the same gallery, and it says so", rc == 0 and "UPDATE GALLERY   https://example.com/utah/" in log
      and "Was at /southwest/ when last published" in log and "Which?" not in log
      and "REPLACE" not in log and at("utah")["id"] == page_id, log[:900])
check("in the same folder, with nothing uploaded again", folders() == {"utah"} and len(Ghost.pages) == 1
      and "0 uploaded, 6 already" in log and set(records()) == {"utah"})
rename("utah", "southwest")
publish("southwest", *BUCKET, "--yes")
rc, log = publish("utah", *BUCKET, answers=["2"])
check("2 makes a separate gallery at the old slug", rc == 0 and at("utah") and at("southwest")
      and at("utah")["id"] != page_id, log[-400:])
check("in a folder of its own", folders() == {"utah", "utah-2"}
      and 'data-psc-gallery="utah-2"' in markup("utah") and "Bucket folder: utah-2" in log)
check("which does not claim the other's tags", not gal.earlier_slugs(markup("utah")))
rc, log = publish("utah", *BUCKET, "--yes")
check("and it is not asked about again", rc == 0 and "Which?" not in log and "renamed" not in log
      and folders() == {"utah", "utah-2"} and set(records()) == {"utah", "southwest"}
      and not gal.earlier_slugs(markup("utah")))
rename("utah", "zion")
rc, log = publish("utah", *BUCKET, "--new-gallery")
check("--new-gallery does the same unattended", rc == 0 and at("utah") and at("zion")
      and folders() == {"utah", "utah-2", "utah-3"}, f"{folders()} {log[-300:]}")
rc, log = publish("utah", *BUCKET, "--new-gallery", "--yes")
check("but not over a page that is there", rc == 1 and "already exists" in log)

print("\n--- published from another computer, or the records were lost")
reset()
publish("utah", *BUCKET)
rename("utah", "utah-2026")
DB.unlink()
rc, log = publish("utah", *BUCKET, answers=["1"])
check("found by the folder its page names", rc == 0 and "RENAMED GALLERY   https://example.com/utah-2026/" in log
      and len(Ghost.pages) == 1 and folders() == {"utah"}, log[-400:])
check("with its old address kept for tags", gal.earlier_slugs(markup("utah-2026")) == ["utah"])

DB.unlink()
rc, log = publish("utah-2026", *BUCKET, answers=["n"])
check("a gallery not on record is still a warning", "REPLACE GALLERY" in log
      and "no record of publishing it" in log and "Replace this gallery?" in log, log[:900])

print("\n--- images stored in Ghost")
reset()
publish("plain")
rename("plain", "plainer")
n = Ghost.uploads
rc, log = publish("plain", answers=["1"])
check("a rename is recognized by its ID", rc == 0 and at("plainer") and not at("plain")
      and Ghost.uploads == n and gal.earlier_slugs(markup("plainer")) == ["plain"], log[-300:])

print("\n=== deleted in Ghost ===")
reset()
publish("private", *BUCKET, "--access", "members")
Ghost.pages.clear()
rc, log = publish("private", *BUCKET, asks=True)
check("a members-only gallery is not published open unasked", rc == 1 and not Ghost.pages
      and "It was members only" in log and "--access members" in flat(log), log[-400:])
rc, log = publish("private", *BUCKET, live=False)
check("as a draft it only warns", rc == 0 and "It was members only" in log and at("private")["status"] == "draft")
reset()
publish("again", *BUCKET)
Ghost.pages.clear()
for how, kw in (("no", {"answers": ["n"]}), ("nobody there", {"asks": True})):
    rc, log = publish("again", *BUCKET, **kw)
    check(f"it is not published again without a yes ({how})", rc == 1 and not Ghost.pages, log[-300:])
rc, log = publish("again", *BUCKET, answers=["y"])
check("with one it is", rc == 0 and at("again") and log.count("[y/N]") == 1, log[-300:])
check("it says it was deleted, and reuses its images", "DELETED GALLERY   https://example.com/again/" in log
      and "deleted from Ghost, last published " in log and "! This gallery was deleted" in log
      and "Publish it again?" in log and "all 6 images are already in my-gallery/photo-scout/again" in log
      and "0 uploaded, 6 already" in log and folders() == {"again"}, log)
rc, log = publish("again", *BUCKET, "--yes")
check("after that it is an ordinary update", "DELETED" not in log and "UPDATE GALLERY" in log)
check("the new ID takes the old one's place", list(records()) == ["again"]
      and records()["again"]["page_id"] == at("again")["id"])
Ghost.pages.clear()
Store.files.clear()
rc, log = publish("again", *BUCKET)
check("images deleted from the bucket are uploaded again, and counted", "Upload    6 images" in log and rc == 0 and len(Store.files) == FILES)
reset()
Store.files["photo-scout/half/psc-0000000000000000-00000000-t.jpg"] = (1, None)
conn = pg.Manifest(DB)
conn.s3_put("s3.us-east-1.amazonaws.com|my-gallery|photo-scout|half", "0" * 16, "thumb", "x", "y")
conn.commit()
conn.conn.close()
rc, log = publish("half", *BUCKET)
check("an upload that never finished is not called deleted for certain",
      rc == 0 and "its page may have been deleted" in log and "NEW GALLERY" in log, log[:900])

print("\n=== a page ID changed by a restore ===")


def restore(slug):
    page = at(slug)
    del Ghost.pages[page["id"]]
    return Ghost.make(page["slug"], page["title"], page["lexical"], page["status"], page["visibility"])


reset()
publish("one", *BUCKET)
publish("two", *BUCKET)
new = restore("one")
rc, log = publish("two", *BUCKET, "--yes")
check("noticed on another gallery's publish, and put right", rc == 0 and "new page ID" in log
      and records()["one"]["page_id"] == new["id"] and "deleted galler" not in log, log[-400:])
new = restore("one")
rename("one", "uno")
rc, log = publish("one", *BUCKET, answers=["1"])
check("renamed as well: still found", rc == 0 and records()["uno"]["page_id"] == new["id"]
      and set(records()) == {"uno", "two"}, f"{set(records())} {log[-300:]}")
restore("two")
Ghost.make("two-copy", "Copy", at("two")["lexical"])
rename("two", "dos")
before = records()
rc, log = publish("two", *BUCKET, "--yes")
check("two pages it could be: no guess, and the records are left alone", rc == 1
      and "/dos/" in log and "/two-copy/" in log and records() == before, log[-400:])

print("\n=== a page duplicated in Ghost ===")
reset()
publish("trip", *BUCKET)
Ghost.make("trip-copy", "Copy", at("trip")["lexical"], visibility="paid")
rc, log = publish("trip-copy", *BUCKET, "--yes")
check("the copy gets a folder of its own", rc == 0 and folders() == {"trip", "trip-copy"}
      and 'data-psc-gallery="trip-copy"' in markup("trip-copy"), log[-300:])
check("and the original keeps its own", 'data-psc-gallery="trip"' in markup("trip"))

print("\n=== --s3-delete with a shared folder ===")
reset()
publish("trip", *BUCKET)
ORPHAN = "photo-scout/trip/psc-00000000000000aa-0000beef-t.jpg"
Store.files[ORPHAN] = (10, None)
Ghost.posts["p1"] = {"id": "p1", "slug": "story", "status": "published", "html":
                     '<img src="https://example.com/psc-img/trip/psc-00000000000000aa-0000beef-t.jpg">'}
rc, log = publish("trip", *BUCKET, "--yes", "--s3-delete", "soft")
check("nothing goes while a post shows an image from it", ORPHAN in Store.files
      and "nothing was deleted, because /story/ also uses images" in log, log[-300:])
Ghost.down = {"browse"}
rc, log = publish("trip", *BUCKET, "--yes", "--s3-delete", "soft")
check("nor if the site could not be searched", rc == 1 and ORPHAN in Store.files
      and "nothing was deleted" in log)
Ghost.down = set()
Ghost.posts.clear()
rc, log = publish("trip", *BUCKET, "--yes", "--s3-delete", "soft")
check("otherwise it works as before", rc == 0 and ORPHAN not in Store.files
      and len(Store.files) == FILES, log[-300:])

print("\n=== the note about deleted galleries ===")
reset()
publish("keep", *BUCKET)
publish("gone", *BUCKET)
Ghost.calls = []
rc, log = publish("keep", *BUCKET, "--yes")
check("nothing to say while every page is there", "deleted galler" not in log)
check("and no search of the whole site", "browse" not in Ghost.calls, str(Ghost.calls))
rename("gone", "moved-on")
rc, log = publish("keep", *BUCKET, "--yes")
check("a renamed one is not called deleted, and its record follows", "deleted galler" not in log
      and set(records()) == {"keep", "moved-on"})
del Ghost.pages[at("moved-on")["id"]]
rc, log = publish("other", *BUCKET)
check("a deleted one is named on any publish, with its files", rc == 0
      and "- 1 deleted gallery still has files in your bucket: gone (6 files" in flat(log)
      and "--list-galleries" in log, log[-300:])
Ghost.down = {"get"}
rc, log = publish("keep", *BUCKET, "--yes")
check("a failed check is only a note, and nothing is called deleted", rc == 0
      and "Could not check for deleted galleries" in log and "deleted gallery still" not in log)
Ghost.down = set()
rc, log = run("--site", "https://second.example", "--key", KEY, "--slug", "x", *BUCKET, "--yes")
check("another site's galleries are not called deleted", "deleted galler" not in log)
rc, log = publish("plain-one")
check("said only on --s3-upload runs", "deleted galler" not in log)
Store.files = {k: v for k, v in Store.files.items() if "/gone/" not in k}
rc, log = publish("keep", *BUCKET, "--yes")
check("it stops once the folder is gone, and is forgotten", "deleted galler" not in log
      and "moved-on" not in records())

print("\n=== a post with the same address ===")
reset()
Ghost.posts["p"] = {"id": "p", "slug": "photos", "status": "published"}
rc, log = publish("photos")
check("said, but it stops nothing", rc == 0 and "A post also has the address /photos/" in log)

print("\n=== --list-galleries ===")
reset()
rc, log = run("--list-galleries")
check("nothing published yet", rc == 0 and "No galleries found" in log and not DB.exists())
publish("alive", *BUCKET)
publish("shifted", *BUCKET)
publish("doomed", *BUCKET)
publish("local-one")
publish("local-two")
rename("shifted", "shifted-2026")
del Ghost.pages[at("doomed")["id"]]
del Ghost.pages[at("local-two")["id"]]
Store.files["photo-scout/alive/psc-00000000000000aa-0000beef-t.jpg"] = (10, None)
Store.files["photo-scout/stranger/psc-00000000000000bb-0000beef-t.jpg"] = (10, None)
Store.files["photo-scout/not-ours/budget.xlsx"] = (10, None)
Store.files["elsewhere/alive/psc-00000000000000cc-0000beef-t.jpg"] = (10, None)


def row(log, name):
    """A line of the table, as its cells."""
    line = next((ln.split("] ", 1)[1] for ln in log.splitlines() if f"]   {name} " in ln), "")
    return [c.strip() for c in line.strip().split("  ") if c.strip()]


before = (records(), dict(Store.files), copy.deepcopy(Ghost.pages))
Ghost.calls = []
rc, log = run("--list-galleries")
check("on its own it needs no key, site or bucket", rc == 0 and not Ghost.calls, log)
check("and lists what was published from here", row(log, "alive")[:4] == ["alive", "/alive/", "not checked", "6"]
      and row(log, "/local-one/")[1] == "not checked", log)
check("saying it is from the records", "from this computer's records" in log)
rc, log = run("--list-galleries", "--site", "https://example.com")
check("a site without a key says so, and still lists", rc == 0 and "pages are not checked" in log
      and row(log, "alive"))
rc, log = run("--list-galleries", *SITE)
check("with the site: what is live, renamed and deleted",
      row(log, "alive")[1:3] == ["/alive/", "published"]
      and row(log, "shifted")[1:3] == ["/shifted-2026/", "published, renamed"]
      and row(log, "doomed")[1:3] == ["none", "page deleted"], log)
check("those with images in Ghost too, pointing to its cleanup",
      row(log, "/local-one/")[1] == "published" and row(log, "/local-two/")[1] == "page deleted"
      and "--ghost-cleanup list" in log)
rc, log = run("--list-galleries", *SITE, *BUCKET)
check("with the bucket: files, size and what is unused",
      row(log, "alive")[3] == "7" and row(log, "alive")[5] == "1"
      and row(log, "shifted")[5] == "0" and row(log, "doomed")[5] == "all", log)
check("a folder this computer has no record of is found", row(log, "stranger")[1:3] == ["none", "no page found"])
check("nothing outside the folder, and nothing that is not ours", "not-ours" not in log and "7" == row(log, "alive")[3])
check("it says to delete the folder, not the bucket", "doomed, stranger" in log.replace("stranger, doomed", "doomed, stranger")
      and "not the bucket" in log and "--s3-delete soft" in log)
publish("shifted", *BUCKET, "--new-gallery")
rc, log2 = run("--list-galleries", *SITE, *BUCKET)
check("a new gallery at a renamed one's old address is not called renamed",
      row(log2, "shifted-2")[1:3] == ["/shifted/", "published"]
      and row(log2, "shifted")[1:3] == ["/shifted-2026/", "published, renamed"], log2)
del Ghost.pages[at("shifted")["id"]]
Store.files = {k: v for k, v in Store.files.items() if "/shifted-2/" not in k}
check("it changes nothing in Ghost or the bucket", dict(Store.files) == before[1] and Ghost.pages == before[2])
check("the records have the new address", "shifted-2026" in records())
rc, log = run("--list-galleries", *BUCKET)
check("the bucket without a site: files, and unused unknown", rc == 0 and row(log, "alive")[5] == "?", log)
Store.files = {k: v for k, v in Store.files.items() if "/doomed/" not in k}
rc, log = run("--list-galleries", *SITE, *BUCKET)
check("a deleted gallery whose folder is gone drops off, and it says so", not row(log, "doomed")
      and "doomed" not in records() and any("Cleared from the records:" in ln and "doomed" in ln for ln in log.splitlines()), log)
rc, log = run("--list-galleries", *SITE, *BUCKET)
check("said once", "Cleared" not in log and "doomed" not in log)
rc, log = run("--list-galleries")
check("from the plain list as well", not row(log, "doomed") and row(log, "alive"))
DB.unlink()
rc, log = run("--list-galleries", *SITE, *BUCKET)
check("with no records at all, the IDs are learned from the site",
      {"alive", "shifted-2026", "local-one"} <= set(records()), str(set(records())))
rename("alive", "alive-too")
rc, log = publish("alive", *BUCKET, "--yes")
check("so a later rename is recognized", rc == 1 and "RENAMED GALLERY   https://example.com/alive-too/" in log)
Store.broken = True
before = records()
rc, log = run("--list-galleries", *SITE, *BUCKET)
check("a bucket that can't be read is an error, and forgets nothing", rc == 1 and "AccessDenied" in log
      and records() == before)
Store.broken = False
Ghost.down = {"browse"}
rc, log = run("--list-galleries", *SITE)
check("so is a site that can't be", rc == 1 and "ERROR" in log and records() == before)
Ghost.down = set()
publish("alive-too", "--yes")
rc, log = run("--list-galleries", *SITE, *BUCKET)
check("a gallery moved from the bucket to Ghost leaves its folder unused",
      row(log, "alive")[2] == "images now in Ghost" and row(log, "alive")[5] == "all", log)
rc, log = run("--list-galleries", "--site", "http://example.com", "--key", KEY)
check("never over plain http", rc == 2 and "plain http" in log)
rc, log = run("--list-galleries", "--site", "https://example.com", "--key", "not-a-key")
check("a key that isn't one is an error", rc == 2 and "Wanted: the ADMIN API key" in log, log)
for flag in (["--dry-run"], ["--new-gallery"], ["--ghost-cleanup", "list"], [*BUCKET, "--s3-delete"]):
    rc, log = run("--list-galleries", *SITE, *flag)
    check(f"not together with {flag[-1] if flag[0] == '--s3-upload' else flag[0]}", rc == 2 and "on its own" in log, log[-200:])

check("every run closed its records, however it ended", len(opened) > 50 and not left_open(),
      f"{left_open()} of {len(opened)} open")

print("\n--- a deleted gallery with its images in Ghost")
reset()
publish("stays")
publish("old-trip")
publish("older-trip")
for slug in ("old-trip", "older-trip"):
    del Ghost.pages[at(slug)["id"]]
rc, log = run("--list-galleries", *SITE)
check("nobody there: listed, not asked about, and kept", rc == 0 and "Stop listing" not in log
      and row(log, "/old-trip/")[1] == "page deleted" and len(records()) == 3, log)
for answer in ("", "n"):
    rc, log = run("--list-galleries", *SITE, answers=[answer])
    check(f"{answer!r}: kept, with where to find the images", len(records()) == 3
          and "--ghost-cleanup list" in log and log.count("Stop listing") == 1, log)
rc, log = run("--list-galleries", answers=["y"])
check("not asked without looking at the site", "Stop listing" not in log and len(records()) == 3)
Ghost.down = {"browse"}
rc, log = run("--list-galleries", *SITE, answers=["y"])
check("nor when the site can't be read", rc == 1 and "Stop listing" not in log and len(records()) == 3)
Ghost.down = set()
before = pg.Manifest(DB)
kept = before.count()
before.conn.close()
rc, log = run("--list-galleries", *SITE, answers=["y"])
after = pg.Manifest(DB)
check("yes: both cleared, and the one still there is not", set(records()) == {"stays"}
      and "Cleared from the records." in log, log)
check("the image records are left for Ghost cleanup", kept and after.count() == kept)
after.conn.close()
rc, log = run("--list-galleries", *SITE, answers=["y"])
check("and it is not asked again", "Stop listing" not in log and "old-trip" not in log)

print("\n--- one that had moved from a bucket to Ghost")
reset()
publish("mover", *BUCKET)
publish("mover", "--yes")
del Ghost.pages[at("mover")["id"]]
Store.files.clear()
rc, log = run("--list-galleries", *SITE, *BUCKET)
check("an empty folder does not clear it unasked", "mover" in records()
      and row(log, "/mover/")[1] == "page deleted", log)
rc, log = run("--list-galleries", *SITE, *BUCKET, answers=["y"])
check("a yes does", not records())
check("every run still closed its records", not left_open())

print("\n=== the summary ===")
reset()
publish("one", "--access", "members")
rename("one", "one-new")
rc, log = publish("one", answers=[""])
check("a new gallery beside a renamed one says who can open it", "New       3 photos, published, members only" in log
      and "separate gallery at /one/ (open to everyone)" in log, log)
reset()
publish("photos", "--access", "members")
rc, log = publish("photos", "--access", "public", live=False, answers=["n"])
check("everything to look at is in one place, with one question", log.count("[y/N]") == 1
      and "! Goes OFFLINE" in log and "! Access changes: members only -> open to everyone" in log, log)
rc, log = publish("photos", answers=["n"])
check("the page's own access is shown when --access is left out",
      "New       3 photos, published, members only" in log and "Access changes" not in log, log)
check("sign-up is only mentioned when access is new", "invite-only" not in log)
at("photos")["status"] = "draft"
rc, log = publish("photos", answers=["n"])
check("a draft going up is pointed out", "! Goes LIVE" in log and "Now       3 photos, draft" in log, log)
rc, log = publish("fresh", "--access", "members")
check("for a new one it is", "invite-only" in log and "NEW GALLERY" in log)
at("photos")["title"] = "About"
check("no color codes in a file", "\033" not in log)


class Screen(io.StringIO):
    def isatty(self): return True


saved = {k: pg.os.environ.get(k) for k in ("NO_COLOR", "TERM")}
real_os = pg.os.name
try:
    pg.os.environ.pop("NO_COLOR", None)
    pg.os.environ["TERM"] = "xterm"
    screen = Screen()
    with contextlib.redirect_stdout(screen):
        lit = pg.colors()
        pg.show("    ! look", "alert")
        pg.show("plain")
    if real_os != "nt":                       # a pretend screen is no Windows console
        check("color on a screen, for what matters", lit and "\033[33m    ! look\033[0m\nplain\n" == screen.getvalue(),
              repr(screen.getvalue()))
    pg.os.environ["NO_COLOR"] = "1"
    with contextlib.redirect_stdout(Screen()):
        lit = pg.colors()
    check("none with NO_COLOR set", not lit)
finally:
    for k, v in saved.items():
        pg.os.environ.pop(k, None)
        if v is not None:
            pg.os.environ[k] = v

print("\n=== the ending ===")
reset()
rc, log = publish("photos", *BUCKET, live=False)
check("a new page: what it is, and what is next for a draft", "  CREATED   https://example.com/photos/" in log
      and "3 photos, draft" in log.split("CREATED")[1] and "Publish it from Ghost admin" in log, log[-600:])
rc, log = publish("photos", *BUCKET, "--yes", "--access", "members")
end = log.split("  UPDATED   ")[1]
check("a change of access is said", "3 photos, published, members only (was open to everyone)" in end, end)
check("and nothing more, with nothing to do", "  ! " not in end and "  - " not in end, end)
rc, log = publish("photos", *BUCKET, "--yes", "--show-hidden")
end = log.split("  UPDATED   ")[1]
check("with --show-hidden, how to take it off again", "- This page has the hide boxes on it" in end
      and "1. If you changed anything there" in end and str(OUT) in end
      and "2. Publish again without --show-hidden. Add --s3-delete soft" in end, end)

print("\n=== reading a page ===")
check("folder names are checked before use",
      gal.label('data-psc-gallery="../../etc"') == "" and gal.label('data-psc-gallery="ok-1"') == "ok-1")
check("so are earlier addresses", gal.earlier_slugs('data-psc-was="ok ../x &lt;b&gt; two"') == ["ok", "two"])
for bad in ({}, {"lexical": "{"}, {"lexical": "[]"}, {"lexical": '{"root": 5}'}, {"lexical": None}):
    check(f"{bad} is not a gallery", gal.card(bad) == "")
check("a date in words", gal.nice_date(time.mktime((2026, 12, 27, 17, 33, 0, 0, 0, -1)), clock=True)
      == "December 27, 2026, 5:33 pm" and gal.nice_date("nonsense") == "")

print("\n=== the name tags are kept under ===")


def name(slug):
    return gal.label(markup(slug), gal._NAME)


for where in ((), BUCKET):
    kind = "bucket" if where else "Ghost"
    reset()
    publish("trip", *where)
    rename("trip", "trip-new")
    publish("trip", *where, answers=["1"])
    first = name("trip-new")
    rename("trip-new", "trip")
    publish("trip", *where, "--yes")
    check(f"{kind}: the same through a rename and back", first == name("trip") == "trip")
    rename("trip", "trip-new")
    publish("trip", *where, answers=["2"])
    check(f"{kind}: a new gallery at the old address has its own", name("trip") == "trip-2"
          and name("trip-new") == "trip", f"{name('trip')} {name('trip-new')}")
    publish("trip", *where, "--yes")
    publish("trip-new", *where, "--yes")
    check(f"{kind}: and both keep them", name("trip") == "trip-2" and name("trip-new") == "trip")
    reset()
    publish("again", *where)
    Ghost.pages.clear()
    publish("again", *where)
    check(f"{kind}: a deleted gallery published again gets its tags back", name("again") == "again")
reset()
publish("home")
publish("home", *BUCKET, "--yes")
rename("home", "house")
publish("house", "--yes")
check("the same when its images move between Ghost and a bucket", name("house") == "home")

print("\n=== tags after a rename, in a browser ===")
sync_playwright = _tools.find_browser()
if sync_playwright:
    with sync_playwright() as pw:
        br = pw.chromium.launch()
        P = br.new_context().new_page()
        errors = []
        P.on("pageerror", lambda e: errors.append(str(e)))

        def serve(route):
            slug = route.request.url.rstrip("/").rsplit("/", 1)[1]
            route.fulfill(body="<!doctype html><body>" + markup(slug) if at(slug) else "<p>",
                          content_type="text/html; charset=utf-8")
        P.route("**/*", serve)

        def visit(slug):
            P.goto(f"https://example.com/{slug}/"); P.wait_for_timeout(250)

        def stored(key):
            return json.loads(P.evaluate("k => localStorage.getItem(k)", f"psc-tags:{key}") or "null")

        def put(key, tags):
            P.evaluate("([k, v]) => localStorage.setItem(k, v)", [f"psc-tags:{key}", json.dumps(tags)])

        def shown(n):
            return P.eval_on_selector_all(f'.psc-card[data-photo-id="{ids[n]}"]',
                                          "e => e[0].dataset.tags.split('|').filter(Boolean)")

        def add(n, tag):
            box = P.locator(f'.psc-card[data-photo-id="{ids[n]}"] .psc-taginput')
            box.fill(tag); box.press("Enter"); P.wait_for_timeout(100)

        reset()
        publish("trip", "--view", "all")
        ids = [p["id"] for p in json.loads(gal._DATA.search(markup("trip")).group(1).replace("<\\/", "</"))["p"]]
        visit("trip")
        add(0, "Sunset"); add(0, "Utah"); add(1, "Sunset"); add(1, "Utah")
        check("tags are kept under the gallery's name", stored("trip") ==
              {ids[0]: ["Sunset", "Utah"], ids[1]: ["Sunset", "Utah"]} and stored("/trip/") is None, str(stored("trip")))
        rename("trip", "trip-new")
        visit("trip-new")
        check("there after a rename, before it is even published again", shown(0) == ["sunset", "utah"], str(shown(0)))
        publish("trip-new", "--view", "all", "--yes")
        visit("trip-new")
        add(0, "Beach"); add(2, "Family")
        P.locator(f'.psc-card[data-photo-id="{ids[1]}"] .psc-tag', has_text="Utah").locator("button").first.click()
        P.wait_for_timeout(100)
        rename("trip-new", "trip")
        publish("trip", "--view", "all", "--yes")
        visit("trip")
        check("renamed back: a tag added in between is there", shown(0) == ["beach", "sunset", "utah"], str(shown(0)))
        check("one removed in between stays removed", shown(1) == ["sunset"], str(shown(1)))
        check("and a newly tagged photograph keeps its tag", shown(2) == ["family"], str(shown(2)))
        rename("trip", "trip-new")
        publish("trip", "--view", "all", answers=["2"])
        visit("trip")
        check("a separate gallery at the old address starts without them", shown(0) == [], str(shown(0)))

        print("\n--- tags saved by address, from before")
        reset()
        publish("old-name")
        rename("old-name", "new-name")
        publish("new-name", "--yes")
        P.evaluate("() => localStorage.clear()")
        put("/old-name/", {ids[0]: ["Fall"], ids[1]: ["Old"], "f" * 16: ["Not here"]})
        put("/new-name/", {ids[1]: ["New"]})
        visit("new-name")
        check("are brought in, those at the present address first",
              stored("old-name") == {ids[0]: ["Fall"], ids[1]: ["New"]}, str(stored("old-name")))
        put("old-name", {})
        P.reload(); P.wait_for_timeout(250)
        check("only once, so a tag removed since does not come back", stored("old-name") == {})
        P.evaluate("() => { localStorage.clear(); localStorage.setItem('psc-tags:/new-name/', '{ broken'); }")
        P.reload(); P.wait_for_timeout(250)
        check("damaged ones are ignored", not errors and stored("old-name") == {}, str(errors))
        br.close()

shutil.rmtree(SCRATCH, ignore_errors=True)
finish()

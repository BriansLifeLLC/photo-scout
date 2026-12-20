"""
--ghost-cleanup: which uploaded images Ghost no longer uses, the quarantine
script that moves them out of a Docker install's content folder, its restore
script, and forgetting what was moved.

A mock Ghost serves the Admin API's posts and pages and the images in a fake
content folder; a stand-in docker command tells the script where that folder
is. The script itself runs for real, under sh.
"""
import contextlib, io, json, os, re, shutil, subprocess, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("ghost_cleanup")
import photo_scout_ghost as pg                  # noqa: E402
import photo_scout_ghost_cleanup as gc          # noqa: E402

ok = True
def check(label, cond, extra=""):
    global ok
    ok &= bool(cond)
    print(f"{'PASS' if cond else 'FAIL'}  {label}" + (f"  {extra}" if extra else ""))


BASE = SCRATCH / "gc_test"
shutil.rmtree(BASE, ignore_errors=True)
SERVER = BASE / "opt" / "ghost"                 # where Ghost is installed
CONTENT = SERVER / "data" / "ghost"             # its content folder, as a bind mount
IMAGES = CONTENT / "images"
OUT = BASE / "_photo_scout"
MANIFEST = BASE / "publish.sqlite3"
BIN = BASE / "bin"
for d in (IMAGES, OUT, BIN):
    d.mkdir(parents=True)

KEY = "a" * 24 + ":" + "b" * 64
os.environ.pop("GHOST_ADMIN_KEY", None)         # a real one must not stand in for it


def pid(n):
    return f"{n:016x}"


def put(rel, data=b"x" * 100):
    p = IMAGES / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return p


# In use: a gallery still hosted on Ghost uses photographs 1 and 2.
USED = ["2026/08/" + f"psc-{pid(1)}-t.jpg", "2026/08/" + f"psc-{pid(1)}-p.jpg",
        "2026/08/" + f"psc-{pid(2)}-t.jpg", "2026/08/" + f"psc-{pid(2)}-p.jpg"]
# Not used: a gallery that moved to a bucket had photographs 3 and 4.
UNUSED = ["2026/08/" + f"psc-{pid(3)}-t.jpg", "2026/08/" + f"psc-{pid(3)}-p.jpg",
          "2026/09/" + f"psc-{pid(4)}-t.jpg", "2026/09/" + f"psc-{pid(4)}-p.jpg"]
# Not on this computer's record: the copy an edit replaced, which Ghost renamed -1.
OLDER = "2026/08/" + f"psc-{pid(1)}-p-1.jpg"
for rel in USED + UNUSED + [OLDER]:
    put(rel)
# Ghost's own extra copies of an upload: resized versions, and the original
# it keeps when it shrinks one.
EXTRAS_USED = [f"size/w600/2026/08/psc-{pid(1)}-p.jpg", f"2026/08/psc-{pid(1)}-p_o.jpg"]
EXTRAS_UNUSED = [f"size/w600/2026/08/psc-{pid(3)}-p.jpg",
                 f"size/w1000/format/webp/2026/08/psc-{pid(3)}-p.webp",
                 f"2026/08/psc-{pid(3)}-p_o.jpg"]
for rel in EXTRAS_USED + EXTRAS_UNUSED:
    put(rel)
# Never Photo Scout's, whatever the name looks like.
FOREIGN = ["2026/08/holiday.jpg", "2026/08/psc-notours.jpg", f"2026/08/psc-{pid(9)}-x.jpg",
           f"activitypub/psc-{pid(5)}-t.jpg"]
for rel in FOREIGN:
    put(rel)
MOVABLE = sorted("images/" + r for r in UNUSED + [OLDER] + EXTRAS_UNUSED)

# The upload record on the publishing computer.
mf = pg.Manifest(MANIFEST)
for n in (1, 2, 3, 4):
    month = "09" if n == 4 else "08"
    for kind, s in (("thumb", "t"), ("preview", "p")):
        mf.put(pid(n), kind, "sha", f"/content/images/2026/{month}/psc-{pid(n)}-{s}.jpg",
               f"psc-{pid(n)}-{s}.jpg")
mf.commit()
mf.conn.close()

# What the site's posts and pages say. A draft counts as much as a page, and
# a URL in a feature image as much as one in the content.
STATE = {"pages": [
    {"id": "p1", "slug": "best-of-2026", "title": "Best of 2026", "status": "published",
     "lexical": json.dumps({"root": {"children": [{"type": "html", "html":
         f'<img src="__GHOST_URL__/content/images/2026/08/psc-{pid(1)}-t.jpg">'
         f'<a href="/content/images/size/w600/2026/08/psc-{pid(1)}-p.jpg">'}]}})},
    {"id": "p2", "slug": "wyoming", "title": "Wyoming", "status": "published",
     "lexical": json.dumps({"root": {"children": [{"type": "html", "html":
         f'<img src="/psc-img/wyoming/psc-{pid(3)}-t-0badc0de.jpg">'}]}})},
], "posts": [
    {"id": "d1", "slug": "draft", "title": "A draft", "status": "draft",
     "feature_image": f"https://example.test/content/images/2026/08/psc-{pid(2)}-p.jpg",
     "lexical": json.dumps({"root": {"children": [{"type": "html", "html":
         f'<img src="/content/images/2026/08/psc-{pid(2)}-t.jpg">'}]}})},
], "empty": False, "requests": []}


class MockGhost(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body=b"", ctype="application/json", head=False):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if not head:
            self.wfile.write(body)

    def do_GET(self):
        STATE["requests"].append(self.path)
        m = re.match(r"/ghost/api/admin/(posts|pages)/\?limit=100&page=(\d+)", self.path)
        if m:
            if not self.headers.get("Authorization", "").startswith("Ghost "):
                return self._send(401, b"{}")
            what, page = m.group(1), int(m.group(2))
            items = [] if STATE["empty"] else STATE[what]
            # One item a page, so the paging is exercised.
            body = {what: items[page - 1:page],
                    "meta": {"pagination": {"next": page + 1 if page < len(items) else None}}}
            return self._send(200, json.dumps(body).encode())
        self._send(404, b"{}")

    def do_HEAD(self):
        STATE["requests"].append("HEAD " + self.path)
        if self.path.startswith("/content/images/"):
            there = (CONTENT / self.path.lstrip("/").removeprefix("content/")).is_file()
            return self._send(200 if there else 404, ctype="image/jpeg", head=True)
        self._send(404, head=True)


srv = ThreadingHTTPServer(("127.0.0.1", 0), MockGhost)
threading.Thread(target=srv.serve_forever, daemon=True).start()
SITE = f"http://127.0.0.1:{srv.server_address[1]}"


def run(*args):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        try:
            rc = pg.main(list(args))
        except SystemExit as exc:
            rc = exc.code
    return rc, buf.getvalue()


def ghost(*args):
    return run("--site", SITE, "--manifest", str(MANIFEST), "--out", str(OUT),
               "--insecure-http", *args)


# A stand-in for docker: says which Ghost container runs, and where its
# content folder is on the server.
(BIN / "docker").write_text("""#!/bin/sh
case "$1" in
  ps) case "$*" in *--filter*) printf '%s' "${DOCKER_IDS-}" ;; *) printf '%s' "${DOCKER_IMAGES-}" ;; esac ;;
  inspect) printf '%s\\n' "${DOCKER_MOUNT-}" ;;
esac
""")
(BIN / "docker").chmod(0o755)
ENV = dict(os.environ, PATH=f"{BIN}{os.pathsep}{os.environ['PATH']}", DOCKER_IDS="c0ffee\n",
           DOCKER_MOUNT=str(CONTENT))


def script(*args, cwd=SERVER, env=None, stdin=subprocess.DEVNULL):
    r = subprocess.run(["sh", str(OUT / gc.SCRIPT_NAME), *args], cwd=cwd, env=env or ENV,
                       stdin=stdin, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout + r.stderr


def on_disk():
    return sorted(str(p.relative_to(CONTENT)) for p in IMAGES.rglob("*") if p.is_file())


print("=== on its own, it only explains ===")
before = len(STATE["requests"])
rc, log = run("--ghost-cleanup")
check("no option: explains list and forget, and needs nothing else",
      rc == 0 and "--ghost-cleanup list" in log and "--ghost-cleanup forget" in log
      and "Ghost(Pro)" in log, log[:200])
check("and contacts nothing, writes nothing",
      len(STATE["requests"]) == before and not (OUT / gc.SCRIPT_NAME).exists())
rc, log = run("--ghost-cleanup", "tidy", "--site", SITE)
check("an unknown option is refused", rc == 2)
rc, log = run("--ghost-cleanup", "list")
check("list without --site is refused", rc == 2)
rc, log = ghost("--ghost-cleanup", "list", "--dry-run")
check("it runs on its own, not alongside publishing flags",
      rc == 2 and "runs on its own" in log and "--dry-run" in log, log)
rc, log = ghost("--ghost-cleanup", "list")
check("list needs the Admin API key", rc == 2 and "Admin API key" in log, log)
rc, log = run("--site", "http://example.test", "--key", KEY, "--ghost-cleanup", "list",
              "--manifest", str(MANIFEST), "--out", str(OUT))
check("and refuses to send it over plain http", rc == 2 and "plain http" in log, log)

print("\n=== list ===")
STATE["empty"] = True
rc, log = ghost("--key", KEY, "--ghost-cleanup", "list")
check("no posts or pages back: refuses, writing nothing",
      rc == 1 and "no telling" in log and not (OUT / gc.SCRIPT_NAME).exists(), log)
STATE["empty"] = False
rc, log = ghost("--key", KEY, "--ghost-cleanup", "list")
check("reads every post and page, a page at a time",
      rc == 0 and "1 post(s) and 2 page(s) read" in log, log[:300])
check("counts what is on record: in use, and not",
      "8 image(s) uploaded to Ghost from this computer are on record: 4 in use, 4 not used" in log,
      log[:500])
check("says what uses them, drafts and feature images included",
      "Best of 2026 (2)" in log and "A draft (2)" in log, log)
check("names every unused one",
      all(f"/content/images/{u}" in log for u in UNUSED)
      and not any(f"/content/images/{u}" in log for u in USED), log)
check("a gallery on a bucket does not count as using its Ghost copies",
      "Wyoming" not in log)
check("writes the script, and says how to run it",
      (OUT / gc.SCRIPT_NAME).exists() and "sh ghost-quarantine.sh --list" in log and "sudo sh" not in log
      and "--ghost-cleanup forget" in log, log[-600:])
body = (OUT / gc.SCRIPT_NAME).read_text(encoding="utf-8")
check("it has Unix line endings, whatever computer wrote it",
      b"\r" not in (OUT / gc.SCRIPT_NAME).read_bytes())
check("the script carries the images in use, and nothing else from the site",
      all(u[:-4] in body for u in USED) and not any(u[:-4] in body for u in UNUSED)
      and "Best of 2026" not in body and KEY not in body)

# The script is for the server, which runs Linux. Windows has no sh to try it
# with, and the one that comes with Git cannot follow this suite's stand-in docker.
HAVE_SH = os.name != "nt"
if not HAVE_SH:
    print("SKIP  the quarantine and restore scripts run on the server, under Linux")
    for m in MOVABLE:                           # what the script would have moved
        (CONTENT / m).unlink()
else:
    check("the script is POSIX sh, as written", subprocess.run(["sh", "-n", str(OUT / gc.SCRIPT_NAME)]).returncode == 0)

    print("\n=== the quarantine script ===")
    # Uploaded after the script was written, by a publish whose page it never saw.
    LATER = put(f"2026/12/psc-{pid(7)}-t.jpg")
    os.utime(LATER, (LATER.stat().st_atime, LATER.stat().st_mtime + 3600))
    start = on_disk()
    rc, out = script("--list")
    listed = sorted(ln.strip() for ln in out.splitlines() if ln.startswith("    "))
    check("--list: exactly the unused uploads, every copy of each, and older copies by name",
          rc == 0 and listed == MOVABLE, [x for x in listed if x not in MOVABLE] + [x for x in MOVABLE if x not in listed])
    check("an upload newer than the script is never a candidate",
          not any(f"psc-{pid(7)}" in x for x in listed))
    check("what is in use, Ghost's ActivityPub files and other images are never candidates",
          not any(x.endswith(f) for x in listed for f in FOREIGN + USED + EXTRAS_USED))
    check("and it says how much", f"{len(MOVABLE)} file(s)" in out, out[-200:])
    check("--list moves nothing", on_disk() == start)
    rc, out = script()
    check("nobody to answer: nothing moved, and it says how to answer in advance",
          rc == 1 and "Add -y" in out and on_disk() == start
          and not list(SERVER.glob("psc-quarantine-*")), out[-300:])
    rc, out = script(stdin=None, env=dict(ENV, DOCKER_IDS=""))
    check("no Ghost container: refuses", rc == 1 and "no running Ghost container" in out, out)
    rc, out = script(env=dict(ENV, DOCKER_IDS="", DOCKER_IMAGES="c0ffee ghost:6-alpine\n"))
    check("finds a Ghost container by its image when Compose labels are missing",
          rc == 1 and "Add -y" in out, out[-200:])
    rc, out = script(env=dict(ENV, DOCKER_IDS="c0ffee\nbeef\n"))
    check("two Ghost containers: refuses, naming --content", rc == 1 and "--content" in out, out)
    rc, out = script(env=dict(ENV, DOCKER_MOUNT=""))
    check("content kept inside the container: refuses", rc == 1 and "inside itself" in out, out)
    rc, out = script(cwd=IMAGES)
    check("run from inside the content folder: refuses", rc == 1 and "inside Ghost's content folder" in out, out)
    rc, out = script("--content", str(BASE / "nowhere"))
    check("--content that is not Ghost's: refuses", rc == 1 and "no images folder" in out, out)

    rc, out = script("-y")
    quarantine = sorted(SERVER.glob("psc-quarantine-*"))
    q = quarantine[0] if quarantine else SERVER / "missing"
    check("-y: asks nothing, and creates one quarantine folder where it runs",
          rc == 0 and len(quarantine) == 1 and "Continue? yes (-y)" in out
          and f"create the folder {q.name} in {SERVER}" in out, out[-500:])
    check("every movable file moved there, keeping its folders",
          all((q / m).is_file() for m in MOVABLE) and not any((CONTENT / m).exists() for m in MOVABLE))
    check("everything else is where it was",
          on_disk() == sorted(set(start) - set(MOVABLE)), sorted(set(start) - set(on_disk()) - set(MOVABLE)))
    check("nothing in the content folder but what it found was touched",
          not any("quarantine" in str(p) for p in CONTENT.rglob("*")))
    check("the folder holds the list, where they came from, and restore.sh",
          sorted((q / "files.txt").read_text().split()) == MOVABLE
          and (q / "content-folder.txt").read_text().strip() == str(CONTENT)
          and (q / "restore.sh").is_file(), out)
    check("and it says how to restore, delete for good, and forget",
          "restore.sh" in out and "rm -r" in out and "--ghost-cleanup forget" in out, out[-400:])
    rc, out = script("-y")
    check("run again: nothing left to move", rc == 0 and "Nothing to move" in out
          and len(list(SERVER.glob("psc-quarantine-*"))) == 1, out)

print("\n=== forget ===")
rc, log = ghost("--ghost-cleanup", "forget")
left = sorted(r["url_path"] for r in gc.uploads_on_record(MANIFEST))
check("checks every image on record against the site, without the Admin key",
      rc == 0 and "checked 8 image(s)" in log, log)
check("drops what is gone, keeps what is still there",
      left == sorted(f"/content/images/{u}" for u in USED) and "4 gone from the site" in log
      and "4 still there" in log, left)
rc, log = ghost("--ghost-cleanup", "forget")
check("run again: nothing more to drop", "0 gone from the site" in log, log)

if HAVE_SH:
    print("\n=== restore ===")
    r = subprocess.run(["sh", str(q / "restore.sh")], cwd=BASE, stdin=subprocess.DEVNULL,
                       capture_output=True, text=True)
    check("nobody to answer: nothing put back", r.returncode == 1 and "Add -y" in r.stdout
          and not any((CONTENT / m).exists() for m in MOVABLE), r.stdout)
    r = subprocess.run(["sh", str(q / "restore.sh"), "-y"], cwd=BASE, capture_output=True, text=True)
    check("-y: every file back where it was, from anywhere it is run",
          r.returncode == 0 and on_disk() == start and f"Put back {len(MOVABLE)} file(s)" in r.stdout,
          r.stdout + r.stderr)
    check("and it notes a later publish uploads them again if forget already ran",
          "uploads those photographs again" in r.stdout)
    rc, out = script("-y")
    q2 = sorted(set(SERVER.glob("psc-quarantine-*")) - {q})
    check("a second quarantine the same day gets a new folder of its own",
          rc == 0 and len(q2) == 1 and q2[0].name == q.name + "-2", [p.name for p in SERVER.glob("psc-quarantine-*")])
    check("and the first folder is untouched",
          sorted((q / "files.txt").read_text().split()) == MOVABLE
          and sorted(p.name for p in q.iterdir() if p.is_file()) == ["content-folder.txt", "files.txt", "restore.sh"])
    (IMAGES / MOVABLE[-1].removeprefix("images/")).parent.mkdir(parents=True, exist_ok=True)
    (IMAGES / MOVABLE[-1].removeprefix("images/")).write_bytes(b"ghost has one again")
    r = subprocess.run(["sh", str(q2[0] / "restore.sh"), "-y"], capture_output=True, text=True)
    check("restore leaves alone a file Ghost has again",
          "1 were not, because Ghost already has a file there" in r.stdout
          and (IMAGES / MOVABLE[-1].removeprefix("images/")).read_bytes() == b"ghost has one again",
          r.stdout)

    snap = {p: p.read_bytes() for d in (q, q2[0]) for p in d.rglob("*") if p.is_file()}
    r = subprocess.run(["sh", str(q2[0] / "restore.sh"), "-y"], capture_output=True, text=True)
    (SERVER / f"{q.name}-3").write_text("someone else's file")
    rc, out = script("-y")
    check("a name already taken, even by a file, is skipped for the next free one",
          rc == 0 and (SERVER / f"{q.name}-4").is_dir()
          and (SERVER / f"{q.name}-3").read_text() == "someone else's file", out[-300:])
    check("and nothing already in an earlier quarantine folder was written over",
          all(p.read_bytes() == b for p, b in snap.items() if p.exists())
          and all((q / n).exists() for n in ("files.txt", "restore.sh", "content-folder.txt")))
    check("the script refuses to write into a folder that appears in the meantime",
          "set -C" in (OUT / gc.SCRIPT_NAME).read_text()
          and 'mkdir "$HERE/$Q" ||' in (OUT / gc.SCRIPT_NAME).read_text())

    print("\n=== a tampered quarantine folder cannot send files elsewhere ===")
    q4 = SERVER / f"{q.name}-4"
    check("the quarantine folder is private to its owner", (q4.stat().st_mode & 0o077) == 0,
          oct(q4.stat().st_mode))
    OUTSIDE = BASE / "outside"
    OUTSIDE.mkdir()
    listed = (q4 / "files.txt").read_text().split()
    victim = next(f for f in listed if f.startswith("images/2026/09/"))
    (q4 / "files.txt").write_text("../../../outside/escaped.jpg\nimages/../../outside/x.jpg\n"
                                  + "\n".join(listed) + "\n")
    (q4 / "outside").mkdir()
    (q4 / "outside" / "escaped.jpg").write_bytes(b"x")
    month = IMAGES / "2026" / "09"
    shutil.rmtree(month)
    month.symlink_to(OUTSIDE, target_is_directory=True)        # planted after the move
    r = subprocess.run(["sh", str(q4 / "restore.sh"), "-y"], capture_output=True, text=True)
    check("a line with no business in files.txt is skipped, not followed",
          r.stdout.count("not a path this folder's files can have") == 2
          and not (BASE / "outside" / "escaped.jpg").exists(), r.stdout)
    check("a folder that now leads outside Ghost's content is refused",
          f"Could not put back {victim}" in r.stdout and not any(OUTSIDE.iterdir()), r.stdout)
    check("and everything else went back", (IMAGES / listed[0].removeprefix("images/")).exists()
          or listed[0].startswith("images/2026/09/"))
    month.unlink()

print("\n" + ("ALL CHECKS PASSED" if ok else "SOME CHECKS FAILED"))
srv.shutdown()
shutil.rmtree(BASE, ignore_errors=True)
sys.exit(0 if ok else 1)

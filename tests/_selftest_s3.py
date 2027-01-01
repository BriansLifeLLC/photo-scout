"""
--s3-upload: the gallery's images in an S3-compatible bucket instead of Ghost.

A pretend bucket speaks enough of the S3 API for boto3 - list, put, get,
delete, lifecycle and versioning - and can behave like a strict S3-compatible
service that rejects the checksum headers newer SDKs add by default. A
pretend Ghost takes the page, and stands in for the image Worker when the
setup check fetches its test file back.

Checked here: names and destinations, and everything refused before a single
request; that images go to the bucket and never to Ghost; the names, headers
and signing key of every upload; that republishing sends nothing, re-sends a
file that went missing, recognizes another computer's uploads, and renames a
photograph whose content changed; the page pointing at the Worker with its
pass and marker; lifecycle rules that would archive or expire the gallery;
the dry run sending nothing; and --s3-check, passing and failing each way.
"""
import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path

import numpy as np
from PIL import Image

from _shared import check, finish, scorer         # noqa: E402
import _tools                                     # noqa: E402
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("s3")


_tools.need("boto3")
import boto3                      # noqa: E402

import photo_scout as ps          # noqa: E402
import photo_scout_ghost as pg    # noqa: E402
import photo_scout_s3 as s3       # noqa: E402

# Nobody at the keyboard unless a test says so (see Answer), even when the suite
# is run from a terminal: otherwise a deletion prompt waits there for a reply.
pg.interactive = lambda: False
# Asking before publishing has its own suite, galleries.
pg.ASK_TO_PUBLISH = False

WORK = SCRATCH
KEY_ID, SECRET = "PSCTESTKEY0001", "psc-test-secret-value-0123456789"

# The credentials boto3 sees, and nothing from the machine running the tests.
(WORK / "aws_config").write_text("", encoding="utf-8")
(WORK / "aws_credentials").write_text(
    "[gallery]\naws_access_key_id = PSCPROFILEKEY9\n"
    f"aws_secret_access_key = {SECRET}\n", encoding="utf-8")
for k in list(os.environ):
    if k.startswith("AWS_"):
        del os.environ[k]
os.environ.update({"AWS_CONFIG_FILE": str(WORK / "aws_config"),
                   "AWS_SHARED_CREDENTIALS_FILE": str(WORK / "aws_credentials"),
                   "AWS_EC2_METADATA_DISABLED": "true",
                   "AWS_ACCESS_KEY_ID": KEY_ID, "AWS_SECRET_ACCESS_KEY": SECRET})

# ---------------------------------------------------------------------------
# A pretend bucket
# ---------------------------------------------------------------------------
# "objects" is each file's current version; "history" holds its older
# versions and delete markers, oldest first, as a bucket that keeps versions
# does - Backblaze B2 always, Amazon S3 with versioning on.
S3 = {"objects": {}, "history": {}, "requests": [], "strict": False, "lifecycle": None,
      "versioning": None, "versioned": True, "page_size": 1000, "deny_delete": set(),
      "vid": 0, "no_versions_api": False}
NS = "http://s3.amazonaws.com/doc/2006-03-01/"


def new_vid():
    if not S3["versioned"]:
        return "null"
    S3["vid"] += 1
    return f"v{S3['vid']:06d}"


def store_put(key, obj):
    obj["vid"] = new_vid()
    if key in S3["objects"] and S3["versioned"]:
        S3["history"].setdefault(key, []).append(S3["objects"][key])
    S3["objects"][key] = obj


def plain_delete(key):
    """A delete with no version: a marker where versions are kept, gone otherwise."""
    if not S3["versioned"]:
        S3["objects"].pop(key, None)
        return
    if key in S3["objects"]:
        S3["history"].setdefault(key, []).append(S3["objects"].pop(key))
    S3["history"].setdefault(key, []).append({"vid": new_vid(), "marker": True,
                                              "body": b"", "modified": time.time()})


def version_delete(key, vid):
    """Erase one version; whatever is newest afterwards becomes current again."""
    entries = S3["history"].get(key, []) + ([S3["objects"][key]] if key in S3["objects"] else [])
    entries = [e for e in entries if e["vid"] != vid]
    S3["objects"].pop(key, None)
    S3["history"].pop(key, None)
    if entries and not entries[-1].get("marker"):
        S3["objects"][key] = entries[-1]
        entries = entries[:-1]
    if entries:
        S3["history"][key] = entries


def all_entries(key):
    return S3["history"].get(key, []) + ([S3["objects"][key]] if key in S3["objects"] else [])


def iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(ts))


class MockS3(BaseHTTPRequestHandler):
    # HTTP/1.1, so boto3's "Expect: 100-continue" on uploads is answered at
    # once instead of after a timeout.
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _xml(self, code, body, headers=None):
        raw = ('<?xml version="1.0" encoding="UTF-8"?>' + body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/xml")
        self.send_header("Content-Length", str(len(raw)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(raw)

    def _err(self, code, name, msg="error"):
        return self._xml(code, f"<Error><Code>{name}</Code><Message>{msg}</Message></Error>")

    def _parts(self):
        u = urllib.parse.urlsplit(self.path)
        bucket, _, key = u.path.lstrip("/").partition("/")
        return bucket, urllib.parse.unquote(key), urllib.parse.parse_qs(u.query, keep_blank_values=True)

    def _record(self, body=b""):
        bucket, key, q = self._parts()
        S3["requests"].append({"method": self.command, "bucket": bucket, "key": key,
                               "query": sorted(q), "headers": dict(self.headers.items()),
                               "body": body})
        # A strict service turns away what newer SDKs send unless told not to.
        if S3["strict"] and any(h.lower().startswith(("x-amz-checksum-", "x-amz-sdk-checksum"))
                                for h in self.headers.keys()):
            self._err(400, "InvalidArgument", "Unsupported header x-amz-checksum")
            return None
        return bucket, key, q

    def do_GET(self):
        r = self._record()
        if r is None:
            return
        bucket, key, q = r
        if not key and "lifecycle" in q:
            if S3["lifecycle"] == "denied":
                return self._err(403, "AccessDenied")
            if not S3["lifecycle"]:
                return self._err(404, "NoSuchLifecycleConfiguration")
            return self._xml(200, f'<LifecycleConfiguration xmlns="{NS}">{S3["lifecycle"]}'
                                  "</LifecycleConfiguration>")
        if not key and "versioning" in q:
            st = f"<Status>{S3['versioning']}</Status>" if S3["versioning"] else ""
            return self._xml(200, f'<VersioningConfiguration xmlns="{NS}">{st}</VersioningConfiguration>')
        if not key and "versions" in q:
            if S3["no_versions_api"]:
                return self._err(501, "NotImplemented", "no versions here")
            prefix = (q.get("prefix") or [""])[0]
            body = ""
            for k in sorted(set(S3["objects"]) | set(S3["history"])):
                if not k.startswith(prefix):
                    continue
                entries = all_entries(k)
                for i, e in enumerate(reversed(entries)):
                    latest = "true" if i == 0 else "false"
                    if e.get("marker"):
                        body += (f"<DeleteMarker><Key>{k}</Key><VersionId>{e['vid']}</VersionId>"
                                 f"<IsLatest>{latest}</IsLatest><LastModified>{iso(e['modified'])}"
                                 "</LastModified></DeleteMarker>")
                    else:
                        body += (f"<Version><Key>{k}</Key><VersionId>{e['vid']}</VersionId>"
                                 f"<IsLatest>{latest}</IsLatest><LastModified>"
                                 f"{iso(e.get('modified', time.time()))}</LastModified>"
                                 f"<ETag>\"e\"</ETag><Size>{len(e['body'])}</Size>"
                                 "<StorageClass>STANDARD</StorageClass></Version>")
            return self._xml(200, f'<ListVersionsResult xmlns="{NS}"><Name>{bucket}</Name>'
                                  f"<Prefix>{prefix}</Prefix><KeyMarker></KeyMarker>"
                                  "<VersionIdMarker></VersionIdMarker><MaxKeys>1000</MaxKeys>"
                                  f"<IsTruncated>false</IsTruncated>{body}</ListVersionsResult>")
        if not key:
            prefix = (q.get("prefix") or [""])[0]
            start = int((q.get("continuation-token") or ["0"])[0])
            keys = sorted(k for k in S3["objects"] if k.startswith(prefix))
            page = keys[start:start + S3["page_size"]]
            more = start + len(page) < len(keys)
            contents = "".join(f"<Contents><Key>{k}</Key><LastModified>"
                               f"{iso(S3['objects'][k].get('modified', time.time()))}"
                               f"</LastModified><ETag>\"e\"</ETag><Size>{len(S3['objects'][k]['body'])}"
                               "</Size><StorageClass>STANDARD</StorageClass></Contents>"
                               for k in page)
            nxt = f"<NextContinuationToken>{start + len(page)}</NextContinuationToken>" if more else ""
            return self._xml(200, f'<ListBucketResult xmlns="{NS}"><Name>{bucket}</Name>'
                                  f"<Prefix>{prefix}</Prefix><KeyCount>{len(page)}</KeyCount>"
                                  f"<MaxKeys>{S3['page_size']}</MaxKeys>"
                                  f"<IsTruncated>{'true' if more else 'false'}</IsTruncated>"
                                  f"{nxt}{contents}</ListBucketResult>")
        obj = S3["objects"].get(key)
        if not obj:
            return self._err(404, "NoSuchKey")
        self.send_response(200)
        self.send_header("Content-Type", obj["type"])
        self.send_header("Content-Length", str(len(obj["body"])))
        self.end_headers()
        self.wfile.write(obj["body"])

    def do_PUT(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        r = self._record(body)
        if r is None:
            return
        bucket, key, q = r
        store_put(key, {"body": body, "type": self.headers.get("Content-Type", ""),
                        "cache": self.headers.get("Cache-Control", ""),
                        "class": self.headers.get("x-amz-storage-class", ""),
                        "modified": time.time()})
        self.send_response(200)
        self.send_header("ETag", '"e"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_DELETE(self):
        r = self._record()
        if r is None:
            return
        if r[1] in S3["deny_delete"]:
            return self._err(403, "AccessDenied", "not this one")
        if "versionId" in r[2]:
            version_delete(r[1], r[2]["versionId"][0])
        else:
            plain_delete(r[1])
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        # DeleteObjects: POST /<bucket>?delete with an XML list of keys.
        body = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        r = self._record(body)
        if r is None:
            return
        if "delete" not in r[2]:
            return self._err(400, "InvalidRequest")
        errors = ""
        for obj in re.findall(r"<Object>(.*?)</Object>", body.decode(), re.S):
            k = urllib.parse.unquote(re.search(r"<Key>(.*?)</Key>", obj).group(1))
            v = re.search(r"<VersionId>(.*?)</VersionId>", obj)
            if k in S3["deny_delete"]:
                errors += (f"<Error><Key>{k}</Key>" + (f"<VersionId>{v.group(1)}</VersionId>" if v else "")
                           + "<Code>AccessDenied</Code><Message>no</Message></Error>")
            elif v:
                version_delete(k, v.group(1))
            else:
                plain_delete(k)
        return self._xml(200, f'<DeleteResult xmlns="{NS}">{errors}</DeleteResult>')


s3srv = ThreadingHTTPServer(("127.0.0.1", 0), MockS3)
threading.Thread(target=s3srv.serve_forever, daemon=True).start()
ENDPOINT = f"http://127.0.0.1:{s3srv.server_address[1]}"

# ---------------------------------------------------------------------------
# A pretend Ghost, which also answers for the image Worker's check path
# ---------------------------------------------------------------------------
GH = {"pages": {}, "posts": {}, "no_listing": False, "image_uploads": 0, "worker": "ok", "fail_update": False, "updates": 0}


class MockGhost(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _text(self, code, text, ctype="text/plain; charset=utf-8"):
        body = text.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        m = re.match(r"/psc-img/_check/(psc-check-[0-9a-f]{32}\.txt)$", self.path)
        if m:
            mode = GH["worker"]
            if mode == "missing":           # no route: Ghost's own 404 page
                return self._text(404, "<html>Page not found</html>", "text/html")
            if mode == "bucket-error":
                return self._text(502, "The bucket refused the request")
            obj = next((o for k, o in S3["objects"].items()
                        if k.endswith("/_check/" + m.group(1)) or k == "_check/" + m.group(1)), None)
            if mode == "wrong-folder" or not obj:
                return self._text(404, "Not found")
            return self._text(200, obj["body"].decode())
        mm = re.match(r"/ghost/api/admin/pages/slug/([^/?]+)", self.path)
        if mm:
            slug = mm.group(1)
            if slug in GH["pages"]:
                return self._json(200, {"pages": [GH["pages"][slug]]})
            return self._json(404, {"errors": [{"type": "NotFoundError"}]})
        if re.match(r"/ghost/api/admin/(pages|posts)/\?limit=", self.path):
            if GH["no_listing"]:
                return self._json(500, {"errors": [{"message": "Internal server error"}]})
            kind = self.path.split("/")[4]
            return self._json(200, {kind: list(GH[kind].values()), "meta": {}})
        mm = re.match(r"/ghost/api/admin/pages/([^/?]+)/", self.path)
        page = next((p for p in GH["pages"].values() if mm and p["id"] == mm.group(1)), None)
        if page:
            return self._json(200, {"pages": [page]})
        self._json(404, {"error": "no route"})

    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path.startswith("/ghost/api/admin/images/upload"):
            GH["image_uploads"] += 1
            return self._json(201, {"images": [{"url": "https://x/content/images/2026/11/a.jpg"}]})
        body = json.loads(raw)["pages"][0]
        page = dict(body, id="pg_" + body["slug"], updated_at="2026-11-15T00:00:00.000Z",
                    status=body.get("status", "draft"))
        GH["pages"][body["slug"]] = page
        self._json(201, {"pages": [page]})

    def do_PUT(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if GH["fail_update"]:
            return self._json(500, {"errors": [{"message": "Internal server error"}]})
        GH["updates"] += 1
        body = json.loads(raw)["pages"][0]
        page = GH["pages"][body["slug"]]
        page.update(dict(body, updated_at="2026-11-15T00:00:01.000Z"))
        self._json(200, {"pages": [page]})


ghsrv = HTTPServer(("127.0.0.1", 0), MockGhost)
threading.Thread(target=ghsrv.serve_forever, daemon=True).start()
SITE = f"http://127.0.0.1:{ghsrv.server_address[1]}"
ADMIN_KEY = "6413a2b1c9d0e5f708192a3b:" + "0123456789abcdef" * 4

# ---------------------------------------------------------------------------
# A small scored library
# ---------------------------------------------------------------------------
LIB, OUT = WORK / "lib", WORK / "out"
rng = np.random.default_rng(3)
for folder in ("2011-06-28 - Wyoming", "2010 Arches", "2019 Escalante"):
    d = LIB / folder
    d.mkdir(parents=True)
    for i in range(20):
        Image.fromarray(rng.integers(0, 255, (12, 18, 3), dtype=np.uint8)) \
             .resize((900, 600), Image.BICUBIC).save(d / f"DSC_{i:04d}.JPG", "JPEG", quality=90)


ps.Scorer = scorer(lambda n: 5.0 + np.sin(n * 1.7) * .55,
                   lambda n: 4.9 + np.cos(n * 1.2) * .5)


ps.DEFAULT_OUT_DIR = OUT
with contextlib.redirect_stdout(io.StringIO()):
    ps.main(["--root", str(LIB), "--out", str(OUT)])
db = sqlite3.connect(OUT / "scores.sqlite3")
N = db.execute("SELECT COUNT(*) FROM photos WHERE error IS NULL AND dup_of IS NULL "
               "AND verdict IN ('TOP PICK','STRONG')").fetchone()[0]
db.close()
print(f"fixture: {N} shortlisted photographs\n")

MANIFEST = WORK / "publish.sqlite3"


def run(*a, manifest=MANIFEST, site=SITE):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = pg.main(["--site", site, "--out", str(OUT), "--manifest", str(manifest)] + list(a))
    return rc, buf.getvalue()


def publish(*a, **kw):
    return run("--key", ADMIN_KEY, "--slug", "gallery",
               "--s3-upload", "s3://my-gallery/photo-scout",
               "--s3-endpoint", ENDPOINT, *a, **kw)


def puts():
    return [r for r in S3["requests"] if r["method"] == "PUT"]


def gallery_html(slug="gallery"):
    lex = json.loads(GH["pages"][slug]["lexical"])
    return lex["root"]["children"][0]["html"]


def payload(html):
    return json.loads(re.search(r'class="psc-data">(.*?)</script>', html, re.S).group(1)
                      .replace("<\\/", "</"))["p"]


print("=== names and destinations ===")
check("s3://bucket/folder", s3.parse_destination("s3://my-gallery/photo-scout")
      == ("my-gallery", "photo-scout"))
check("bucket/nested/folder, with stray slashes", s3.parse_destination("/b-1/a/b/")
      == ("b-1", "a/b"))
check("a bucket alone", s3.parse_destination("my.bucket") == ("my.bucket", ""))
for bad in ("My-Gallery", "b", "bucket/../x", "bucket/a//b", "bucket/a b", "bucket/./a",
            "s3://", "bucket/" + "x" * 101, "-bucket"):
    try:
        s3.parse_destination(bad)
        check(f"refused: {bad!r}", False)
    except ValueError:
        check(f"refused: {bad!r}", True)
check("no endpoint is Amazon", s3.detect_provider(None) == "aws")
check("an Amazon endpoint is Amazon", s3.detect_provider("https://s3.eu-west-2.amazonaws.com") == "aws")
check("a Backblaze endpoint is B2", s3.detect_provider("https://s3.us-west-004.backblazeb2.com") == "b2")
check("anything else is S3-compatible", s3.detect_provider("http://127.0.0.1:9000") == "s3")
check("unless told otherwise", s3.detect_provider("http://127.0.0.1:9000", "b2") == "b2")
check("B2's region comes from its endpoint",
      s3.b2_region("https://s3.us-west-004.backblazeb2.com") == "us-west-004")
name = s3.object_name("0123456789abcdef", "thumb", "a1b2c3d4" + "0" * 56)
check("object names carry the photograph and its content",
      name == "psc-0123456789abcdef-a1b2c3d4-t.jpg", name)
check("one folder per gallery", s3.object_key("photo-scout", "gallery", name)
      == f"photo-scout/gallery/{name}" and s3.object_key("", "gallery") == "gallery/")
check("a key ID is never printed whole", KEY_ID not in s3.mask_key_id(KEY_ID)
      and s3.mask_key_id(KEY_ID).startswith("PSCT"))

print("\n=== refused before anything is sent ===")
for argv, why, needle in (
        (["--s3-profile", "x"], "--s3-profile without --s3-upload", "only applies with --s3-upload"),
        (["--s3-check"], "--s3-check without --s3-upload", "only applies with --s3-upload"),
        (["--s3-endpoint", ENDPOINT, "--s3-image-url", "/x"], "two of them",
         "only apply with --s3-upload"),
        (["--s3-upload", "Bad Bucket"], "a bad bucket name", "is not a bucket name"),
        (["--s3-upload", "b-ok/../up"], "a folder that climbs out", "is not a usable folder"),
        (["--s3-upload", "b-ok", "--slug", "My Gallery"], "a slug that cannot name a folder",
         "cannot name a bucket folder"),
        (["--s3-upload", "b-ok", "--s3-endpoint", "http://s3.example.com"], "a plain-http endpoint",
         "is plain http")):
    before = len(S3["requests"])
    rc, log = run("--key", ADMIN_KEY, *argv)
    check(f"{why}: refused", rc == 2 and needle in log, log.strip().splitlines()[-1:])
    check(f"{why}: nothing sent", len(S3["requests"]) == before and not GH["pages"])

saved = {k: os.environ.pop(k) for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY")}
rc, log = publish()
check("no credentials: refused, saying where they go", rc == 2 and "no credentials" in log
      and "--s3-profile" in log, log.strip().splitlines()[-1:])
rc, log = publish("--s3-profile", "nope")
check("a profile that does not exist: refused by name", rc == 2 and "'nope'" in log)
os.environ.update(saved)

real_boto3 = sys.modules.get("boto3")
sys.modules["boto3"] = None
rc, log = publish()
sys.modules["boto3"] = real_boto3
check("boto3 missing: refused, with the install line",
      rc == 2 and "pip install -r requirements-s3.txt" in log, log.strip().splitlines()[-1:])
check("and still nothing sent", not puts() and not GH["pages"])

print("\n=== a dry run sends nothing ===")
before = len(S3["requests"])
rc, log = publish("--dry-run")
check("succeeds", rc == 0, log[-300:])
check("not one request to the bucket", len(S3["requests"]) == before)
check("says what it would upload", f"{N * 2} would be uploaded" in log, log)

print("\n=== the first publish ===")
S3["strict"] = True          # behave like a service that rejects checksum headers
S3["page_size"] = 7          # and make the listing come back in pages
rc, log = publish("--access", "public")
check("succeeds", rc == 0, log[-600:])
check("every image went to the bucket", len(puts()) == N * 2, f"{len(puts())} for {N}")
check("and not one to Ghost", GH["image_uploads"] == 0)
keys = sorted(S3["objects"])
check("named folder/gallery/psc-<id>-<content>-<t|p>.jpg",
      all(re.fullmatch(r"photo-scout/gallery/psc-[0-9a-f]{16}-[0-9a-f]{8}-[tp]\.jpg", k)
          for k in keys), keys[:2])
objs = list(S3["objects"].values())
check("stored as JPEGs", all(o["type"] == "image/jpeg" for o in objs))
check("cacheable for a year, since a name never changes content",
      all(o["cache"] == "public, max-age=31536000, immutable" for o in objs))
check("no storage class sent to a service that is not Amazon", all(not o["class"] for o in objs))
check("a strict service accepted every upload: no checksum headers sent",
      not any(h.lower().startswith("x-amz-checksum") for r in puts() for h in r["headers"]))
check("signed with the key from the environment",
      all(f"Credential={KEY_ID}/" in r["headers"].get("Authorization", "") for r in puts()))
check("the run names the bucket, and only part of the key",
      "bucket my-gallery, folder photo-scout" in log and "PSCT..." in log
      and KEY_ID not in log and SECRET not in log, [ln for ln in log.splitlines() if "Images:" in ln])
check("and counts them", f"Images: {N * 2} uploaded, 0 already in the bucket" in log)
check("progress counts every file as it goes",
      [int(n) for n in re.findall(rf"  (\d+) of {N * 2}  \S+", log)] == list(range(1, N * 2 + 1)),
      log[-600:])

# The strict mode is meaningful only if a default client would have failed.
from botocore.config import Config  # noqa: E402
raw = boto3.client("s3", endpoint_url=ENDPOINT, region_name="us-east-1",
                   config=Config(s3={"addressing_style": "path"}))
try:
    raw.put_object(Bucket="my-gallery", Key="probe.txt", Body=b"x")
    check("(a default SDK client is rejected by the strict service)", False,
          "this botocore sends no checksum by default; the strict check proves nothing here")
except Exception:
    check("(a default SDK client is rejected by the strict service)", True)

print("\n=== the page ===")
html = gallery_html()
pl = payload(html)
check("every image comes from the Worker's path",
      all(e["th"].startswith("/psc-img/gallery/psc-") and e["pv"].startswith("/psc-img/gallery/psc-")
          for e in pl), pl[0]["th"])
check("and none from Ghost's storage", "/content/images/" not in html)
check("every address names a file that is in the bucket",
      all(("photo-scout" + e["th"][len("/psc-img"):]) in S3["objects"] for e in pl))
check("the page asks the Worker for a pass", 'data-pass="/psc-img/gallery/_pass"' in html)
check("and carries the marker the Worker looks for", 'data-psc-gallery="gallery"' in html)

print("\n=== publishing again ===")
n0 = len(puts())
rc, log = publish()
check("sends nothing new", rc == 0 and len(puts()) == n0, f"{len(puts()) - n0} sent")
check("and says so", f"0 uploaded, {N * 2} already in the bucket" in log)
check("with no progress lines when there is nothing to send", "Uploading" not in log)
gone = keys[3]
del S3["objects"][gone]
rc, log = publish()
check("a file missing from the bucket is uploaded again - only that one",
      len(puts()) == n0 + 1 and puts()[-1]["key"] == gone, f"{len(puts()) - n0} sent")
n1 = len(puts())
rc, log = publish(manifest=WORK / "other-computer.sqlite3")
check("another computer's uploads are recognized, not sent twice",
      rc == 0 and len(puts()) == n1, f"{len(puts()) - n1} sent")

first = pg.load_shortlist(OUT / "scores.sqlite3", OUT, Path("."))[0]
Image.new("RGB", (40, 30), (200, 30, 30)).save(first["thumb_local"], "JPEG")
rc, log = publish()
new_keys = [r["key"] for r in puts()[n1:]]
check("an edited photograph goes up under a new name",
      len(new_keys) == 1 and new_keys[0] not in keys, new_keys)
check("and the page points at it",
      any(e["th"].endswith(new_keys[0].rsplit("/", 1)[1]) for e in payload(gallery_html()))
      if new_keys else False)

print("\n=== the bucket's rules ===")
S3["lifecycle"] = ("<Rule><ID>to-glacier</ID><Filter><Prefix>photo-scout/</Prefix></Filter>"
                   "<Status>Enabled</Status><Transition><Days>30</Days>"
                   "<StorageClass>GLACIER</StorageClass></Transition></Rule>"
                   "<Rule><ID>expire</ID><Filter><Prefix></Prefix></Filter><Status>Enabled</Status>"
                   "<Expiration><Days>365</Days></Expiration></Rule>"
                   "<Rule><ID>logs</ID><Filter><Prefix>logs/</Prefix></Filter><Status>Enabled</Status>"
                   "<Transition><Days>1</Days><StorageClass>DEEP_ARCHIVE</StorageClass></Transition></Rule>"
                   "<Rule><ID>tagged</ID><Filter><Tag><Key>a</Key><Value>b</Value></Tag></Filter>"
                   "<Status>Enabled</Status><Transition><Days>1</Days>"
                   "<StorageClass>GLACIER</StorageClass></Transition></Rule>"
                   "<Rule><ID>off</ID><Filter><Prefix>photo-scout/</Prefix></Filter><Status>Disabled</Status>"
                   "<Transition><Days>1</Days><StorageClass>GLACIER</StorageClass></Transition></Rule>")
rc, log = publish()
warns = [ln for ln in log.splitlines() if "WARNING" in ln and "rule" in ln]
check("a rule moving the folder to Glacier is called out",
      any("'to-glacier'" in w and "GLACIER after 30 days" in w and "stop loading" in w for w in warns), warns)
check("so is a rule that deletes files", any("'expire'" in w and "after 365 days" in w for w in warns))
check("a rule for another folder, a tagged rule and a disabled rule are not",
      not any(x in " ".join(warns) for x in ("'logs'", "'tagged'", "'off'")), warns)
check("a warning, not a refusal", rc == 0)
S3["lifecycle"] = "denied"
rc, log = publish()
check("rules the key cannot read: a note saying what to check",
      rc == 0 and "could not read the bucket's lifecycle rules" in log)
S3["lifecycle"] = None

print("\n=== switching back to Ghost ===")
rc, log = run("--key", ADMIN_KEY, "--slug", "gallery")
check("without --s3-upload, images go to Ghost as before",
      rc == 0 and GH["image_uploads"] == N * 2, f"{GH['image_uploads']} to Ghost")
check("and the page points at Ghost again",
      "/content/images/" in gallery_html() and "data-pass" not in gallery_html())

print("\n=== --s3-check ===")
S3["strict"] = False
def s3check(*extra):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = pg.main(["--site", SITE, "--out", str(WORK / "no-such-output"),
                      "--s3-upload", "my-gallery/photo-scout", "--s3-endpoint", ENDPOINT,
                      "--s3-check", *extra])
    return rc, buf.getvalue()

before = set(S3["objects"])
GH["worker"] = "ok"
rc, log = s3check()
check("everything working: passes, with no Ghost key and no scores database",
      rc == 0 and "Everything checks out." in log, log[-500:])
check("each step reported", all(s in log for s in ("can list", "can upload", "the Worker serves it",
                                                  "can delete", "no lifecycle rule")))
check("and the test file is gone afterward", set(S3["objects"]) == before)
GH["worker"] = "missing"
rc, log = s3check()
check("no Worker route: fails, and says to add the route",
      rc == 2 and "Add the Worker route" in log, log[-300:])
GH["worker"] = "wrong-folder"
rc, log = s3check()
check("the Worker looking in another folder: says so", rc == 2 and "S3_FOLDER" in log)
GH["worker"] = "bucket-error"
rc, log = s3check()
check("the Worker unable to read the bucket: points at its keys", rc == 2 and "S3_KEY_ID" in log)
check("the test file is cleaned up even when a step fails", set(S3["objects"]) == before)
GH["worker"] = "ok"
rc, log = s3check("--s3-provider", "b2")
check("on Backblaze, a reminder about kept versions", rc == 0 and "Keep only the last version" in log)
S3["versioning"] = "Enabled"
rc, log = s3check()
check("elsewhere, a note only when versioning is on with nothing expiring old versions",
      "Versioning is on" in log)
S3["versioning"] = None
rc, log = s3check("--s3-profile", "gallery")
check("a named profile's key is the one used",
      rc == 0 and "PSCP..." in log
      and "Credential=PSCPROFILEKEY9/" in S3["requests"][-1]["headers"].get("Authorization", ""))

print("\n=== --s3-delete ===")
import builtins  # noqa: E402
S3["strict"] = False
S3["page_size"] = 1000
S3["versioned"], S3["versioning"] = True, "Enabled"   # keeps versions, like B2
GALLERY = "photo-scout/gallery/"
KEEP_LAST = ("<Rule><ID>keep-last</ID><Filter><Prefix></Prefix></Filter><Status>Enabled</Status>"
             "<NoncurrentVersionExpiration><NoncurrentDays>1</NoncurrentDays>"
             "</NoncurrentVersionExpiration></Rule>")


def put(key, body=b"x", age=0):
    store_put(key, {"body": body, "type": "text/plain", "cache": "", "class": "",
                    "modified": time.time() - age})


def deletes():
    return [r for r in S3["requests"] if r["method"] in ("DELETE", "POST")]


def everything(key):
    """Every version and marker the bucket holds under a name."""
    return all_entries(key)


class Answer:
    """Stands in for someone at the keyboard; records what they were asked."""
    def __init__(self, reply):
        self.reply, self.asked = reply, []

    def __enter__(self):
        self._input, self._inter = builtins.input, pg.interactive
        builtins.input = lambda q="": (self.asked.append(q), self.reply)[1]
        pg.interactive = lambda: True
        return self

    def __exit__(self, *a):
        builtins.input, pg.interactive = self._input, self._inter


rc, log = publish()                       # back on the bucket, after the Ghost switch
in_use = {"photo-scout" + e[f][len("/psc-img"):] for e in payload(gallery_html())
          for f in ("th", "pv")}
# The photograph edited earlier left its first thumbnail behind: a real orphan.
EDITED = {k for k in S3["objects"] if k.startswith(GALLERY) and k not in in_use}
check("the edited photograph's old thumbnail is the one file the gallery no longer uses",
      len(EDITED) == 1 and next(iter(EDITED)).endswith("-t.jpg"), EDITED)
check("and the run says so, with how to remove it",
      rc == 0 and "- 1 unused file (" in log and "--s3-delete to list them" in " ".join(log.split())
      and "--s3-delete soft to remove them" in " ".join(log.split()), log[-300:])

ORPHAN = GALLERY + "psc-00000000000000aa-0000beef-t.jpg"
STRAY = GALLERY + "notes.txt"
STRAY_DEEP = GALLERY + "old/stuff.jpg"
OLD_CHECK = f"photo-scout/_check/psc-check-{'a' * 32}.txt"
NEW_CHECK = f"photo-scout/_check/psc-check-{'b' * 32}.txt"
KEEP = ["photo-scout/other/psc-00000000000000bb-0000beef-t.jpg", "photo-scout/other/readme.txt",
        "photo-scout/top.txt", "elsewhere/x.jpg", "photo-scout/gallery-2/notes.txt", NEW_CHECK]


def litter():
    put(ORPHAN, b"o" * 2048)
    put(STRAY, b"s" * 100)
    put(STRAY_DEEP, b"d" * 100)
    put(OLD_CHECK, b"c", age=2 * 3600)
    for k in KEEP:
        put(k)


litter()
GONE = {ORPHAN, STRAY, STRAY_DEEP, OLD_CHECK} | EDITED
S3["lifecycle"] = KEEP_LAST
before = len(deletes())
rc, log = publish()
check("no flag: the note counts everything --s3-delete would remove",
      rc == 0 and "- 5 unused files (" in log, log[-400:])
check("and nothing deleted", len(deletes()) == before and GONE <= set(S3["objects"]))

for argv, label in ((["--s3-delete"], "bare --s3-delete"), (["--s3-delete", "list"], "--s3-delete list")):
    rc, log = publish(*argv)
    check(f"{label}: lists every kind, with sizes",
          rc == 0 and "listing only, nothing deleted" in log
          and "2 image(s) this gallery no longer uses" in log
          and "2 file(s) that are not Photo Scout's" in log
          and "1 leftover --s3-check file(s)" in log and "notes.txt" in log, log[-900:])
    check(f"{label}: and says what the bucket does with a delete",
          "keeps old versions" in log
          and "older and hidden copies are erased 1 day(s) after they're hidden" in log
          and "(rule for the whole bucket)" in log, log[-900:])
    check(f"{label}: then the options, each with what it does",
          "--s3-delete soft" in log and "1-2 days, until the lifecycle rule above erases them" in log
          and "--s3-delete delete  Erase them now, every version." in log
          and "--s3-delete force" in log and "more than half the" in log, log[-900:])
    check(f"{label}: ending with the warning about --yes",
          "Each option asks before doing anything; adding --yes skips the interactive "
          "confirmation prompts and acts immediately. Use with caution" in log)
    check(f"{label}: and deletes nothing", len(deletes()) == before)
check("other galleries, the folder's top, the rest of the bucket and a fresh check are not listed",
      not any(k in log for k in KEEP), [k for k in KEEP if k in log])

u0 = GH["updates"]
rc, log = publish("--dry-run", "--s3-delete", "list")
check("a dry run can list too", rc == 0 and "nothing deleted (dry run)" in log, log[-400:])
check("without touching the page or deleting anything",
      GH["updates"] == u0 and len(deletes()) == before)
for mode in ("soft", "delete", "force"):
    rc, log = publish("--dry-run", "--s3-delete", mode)
    check(f"--s3-delete {mode} on a dry run: refused", rc == 2 and "dry run changes nothing" in log)
rc, log = run("--key", ADMIN_KEY, "--s3-delete")
check("--s3-delete without --s3-upload: refused", rc == 2 and "only applies with --s3-upload" in log)
rc, log = publish("--s3-check", "--s3-delete")
check("--s3-delete with --s3-check: refused", rc == 2 and "nothing for --s3-delete to do" in log)
try:
    with contextlib.redirect_stderr(io.StringIO()):
        rc, log = run("--key", ADMIN_KEY, "--s3-prune")
except SystemExit as exc:
    rc = exc.code
check("the old name is gone", rc == 2)

print("\n--- confirming")
for mode in ("soft", "delete"):
    rc, log = publish("--s3-delete", mode)
    check(f"{mode}, nobody at the keyboard: nothing deleted, and it says why",
          rc == 0 and "nobody here to answer" in log and "--yes" in log
          and len(deletes()) == before and GONE <= set(S3["objects"]), log[-300:])
    for reply in ("n", "", "nope"):
        with Answer(reply) as a:
            rc, log = publish("--s3-delete", mode)
        check(f"{mode}, answered {reply!r}: nothing deleted",
              len(deletes()) == before and GONE <= set(S3["objects"])
              and "nothing was deleted" in log)

with Answer("n") as a:
    publish("--s3-delete", "soft")
check("the soft question names the count, size and bucket, and what happens next",
      a.asked and re.search(r"Soft-delete these 5 file\(s\) \(\d+\.\d KB\) from my-gallery\? "
                            r"They can be restored until the bucket's lifecycle rule erases them\. \[y/N\]",
                            a.asked[0]), a.asked[:1])
with Answer("n") as a:
    publish("--s3-delete", "delete")
check("the delete question says it can't be undone",
      a.asked and re.search(r"Permanently delete these 5 file\(s\) \(\d+\.\d KB\) from my-gallery\? "
                            r"This can't be undone\. \[y/N\]", a.asked[0]), a.asked[:1])

print("\n--- soft")
with Answer("Yes") as a:
    rc, log = publish("--s3-delete", "soft")
check("answered yes: the unused files leave the folder",
      rc == 0 and not (GONE & set(S3["objects"])) and "soft-deleted 5 file(s)" in log, log[-300:])
check("but, on a bucket that keeps versions, as hidden copies that can be restored",
      all(everything(k) and everything(k)[-1].get("marker") and
          any(not e.get("marker") for e in everything(k)) for k in GONE))
check("in a single batch request, naming no versions",
      [r["method"] for r in deletes()[before:]] == ["POST"]
      and "<VersionId>" not in deletes()[-1]["body"].decode())
check("everything the gallery uses is still there", in_use <= set(S3["objects"]))
check("and nothing outside this gallery's folder was touched", all(k in S3["objects"] for k in KEEP))

before = len(deletes())
rc, log = publish("--s3-delete")
check("list now shows the hidden copies as their own group",
      "10 hidden or older copies of files" in log,
      [ln for ln in log.splitlines() if "hidden or older" in ln])
check("as a total only, naming none of them",
      not any(k in log for k in GONE), [ln for ln in log.splitlines() if any(k in ln for k in GONE)])
rc, log = publish("--s3-delete", "soft", "--yes")
check("soft leaves hidden copies alone: nothing to remove", "nothing in" in log
      and len(deletes()) == before, log[-300:])

print("\n--- delete")
litter()
rc, log = publish("--s3-delete", "list")
check("list names each file soft would remove, with its size, upload date and erase time",
      re.search(re.escape(ORPHAN) + r"  2\.0 KB  uploaded \d{4}-\d\d-\d\d \d\d:\d\d  "
                r"erased after \d{4}-\d\d-\d\d \d\d:\d\d$", log, re.M)
      and "about once a day" in log, [ln for ln in log.splitlines() if ORPHAN in ln])
fate = re.search(re.escape(ORPHAN) + r".*erased after (\S+ \S+)", log)
due = time.strftime("%Y-%m-%d %H:%M", time.localtime(time.time() + 86400))
check("a day from now, by the bucket's one-day rule",
      fate and abs(time.mktime(time.strptime(fate.group(1), "%Y-%m-%d %H:%M"))
                   - time.mktime(time.strptime(due, "%Y-%m-%d %H:%M"))) <= 120, fate and fate.group(1))
check("and counts the hidden copies only delete and force erase",
      "2 hidden or older copies of files" in log and "(+" not in log,
      [ln for ln in log.splitlines() if "hidden or older" in ln])
with Answer("n") as a:
    rc, log = publish("--s3-delete", "soft")
check("soft lists the same files, with their erase times, before asking",
      re.search(re.escape(ORPHAN) + r"  2\.0 KB  uploaded .*  erased after ", log) and a.asked,
      [ln for ln in log.splitlines() if ORPHAN in ln])
with Answer("y") as a:
    rc, log = publish("--s3-delete", "delete")
check("the question counts the hidden copies too",
      a.asked and "these 4 file(s)" in a.asked[0] and "and 2 hidden or older copies" in a.asked[0],
      a.asked[:1])
check("answered yes: every version of every unused file is erased",
      rc == 0 and not any(everything(k) for k in GONE - EDITED | {ORPHAN, STRAY, STRAY_DEEP, OLD_CHECK}),
      {k: len(everything(k)) for k in GONE if everything(k)})
check("including the hidden copies left by the earlier soft delete",
      not any(everything(k) for k in EDITED), {k: everything(k) for k in EDITED})
check("by naming each version", all("<VersionId>" in r["body"].decode()
                                    for r in deletes()[before:] if r["method"] == "POST"))
check("everything the gallery uses is still there, current version and all",
      in_use <= set(S3["objects"]))
check("and nothing outside this gallery's folder was touched", all(k in S3["objects"] for k in KEEP))
check("it says so", "erased 4 file(s) and 2 hidden or older copies, every version" in log, log[-300:])
check("delete shows totals only, naming no file",
      "1 image(s) this gallery no longer uses" in log and "2 hidden or older copies" in log
      and not any(k in log.split("Permanently delete")[0] for k in GONE),
      [ln for ln in log.splitlines() if any(k in ln for k in GONE)])

print("\n--- older copies of files still in use")
# Re-uploading a name the bucket already holds leaves the old version behind,
# hidden behind the new one - the way 200 copies appeared on a real bucket.
some = sorted(in_use)[:3]
for k in some:
    store_put(k, dict(S3["objects"][k]))
rc, log = publish("--s3-delete", "delete", "--yes")
check("delete erases the older copies of files in use",
      all(len(everything(k)) == 1 for k in some), {k: len(everything(k)) for k in some})
check("and keeps their current version", all(k in S3["objects"] for k in some))

print("\n--- --yes")
litter()
with Answer("n") as a:
    rc, log = publish("--s3-delete", "delete", "--yes")
check("--yes answers in advance: deleted without asking",
      not a.asked and not any(everything(k) for k in (ORPHAN, STRAY)) and "yes (--yes)" in log, log[-300:])
litter()
with Answer("n") as a:
    rc, log = publish("--s3-delete", "soft", "-y")
check("-y is the same as --yes", not a.asked and not (GONE - EDITED) & set(S3["objects"]))
litter()
rc, log = publish("--yes")
check("--yes on its own deletes nothing", ORPHAN in S3["objects"] and "unused files (" in log)
rc, log = publish("--s3-delete", "delete", "--yes")

print("\n--- more than half a gallery")
MANY = [GALLERY + f"psc-{i:016x}-0000beef-p.jpg" for i in range(len(in_use) + 5)]
for k in MANY:
    put(k)
before = len(deletes())
rc, log = publish("--s3-delete", "list")
check("list names every file, however many",
      all(k in log for k in MANY) and "... and" not in log, sum(k in log for k in MANY))
for mode in ("soft", "delete"):
    rc, log = publish("--s3-delete", mode, "--yes")
    check(f"{mode} " + ("names every file" if mode == "soft" else "names none, only totals"),
          sum(k in log for k in MANY) == (len(MANY) if mode == "soft" else 0)
          and "... and" not in log, sum(k in log for k in MANY))
    check(f"{mode} stops with a warning, even with --yes",
          rc == 0 and "more than half" in log and "--s3-delete force" in log
          and len(deletes()) == before and all(k in S3["objects"] for k in MANY), log[-400:])
with Answer("n") as a:
    rc, log = publish("--s3-delete", "force")
check("force still asks, and the question says it is over half",
      a.asked and "more than half" in a.asked[0] and all(k in S3["objects"] for k in MANY), a.asked[:1])
rc, log = publish("--s3-delete", "force", "--yes")
check("force with --yes: erased, unattended, past the warning",
      not any(everything(k) for k in MANY) and in_use <= set(S3["objects"]), log[-300:])

print("\n--- buckets that differ")
S3["versioned"], S3["versioning"] = False, None
litter()
with Answer("n") as a:
    rc, log = publish("--s3-delete", "soft")
check("no versions kept: soft says it can't be undone",
      a.asked and "This bucket keeps no versions, so this can't be undone." in a.asked[0], a.asked[:1])
rc, log = publish("--s3-delete", "list")
check("and list says soft erases immediately there",
      "keeps no versions" in log and "soft erases them" in log and "immediately, like delete" in log,
      log[-700:])
check("beside each file too", re.search(re.escape(ORPHAN) + r".*  erased immediately$", log, re.M)
      and "about once a day" not in log, [ln for ln in log.splitlines() if ORPHAN in ln])
rc, log = publish("--s3-delete", "delete", "--yes")
check("delete works there too", not any(everything(k) for k in (ORPHAN, STRAY)), log[-300:])
S3["versioned"], S3["versioning"] = True, "Enabled"
S3["lifecycle"] = "denied"
litter()
rc, log = publish("--s3-delete", "list", "--s3-provider", "b2")
check("rules the key cannot read: list says so, and where to look",
      "couldn't be read with this key" in log and "Backblaze web console" in log
      and "Remove them the bucket's usual way" in log, log[-800:])
S3["lifecycle"] = None
rc, log = publish("--s3-delete", "list", "--s3-provider", "b2")
check("no rule erasing old copies: list says they stay, and are billed",
      "no rule erases older or hidden copies" in log and "no lifecycle rule here erases" in log,
      log[-800:])
S3["lifecycle"] = KEEP_LAST
S3["no_versions_api"] = True
rc, log = publish("--s3-delete", "delete", "--yes")
check("a service that cannot list versions: delete refuses, and points to soft",
      rc == 1 and "could not list file versions" in log and "--s3-delete soft" in log
      and ORPHAN in S3["objects"], log[-400:])
rc, log = publish("--s3-delete", "list")
check("while list still works, saying hidden copies aren't shown",
      rc == 0 and "hidden and older copies are not shown" in log and "notes.txt" in log)
S3["no_versions_api"] = False
rc, log = publish("--s3-delete", "delete", "--yes")

print("\n--- the service")
S3["strict"] = True              # turns the batch request away
litter()
rc, log = publish("--s3-delete", "delete", "--yes")
singles = [r for r in S3["requests"][-20:] if r["method"] == "DELETE"]
check("a service that refuses the batch request gets one request per version",
      not any(everything(k) for k in (ORPHAN, STRAY, STRAY_DEEP, OLD_CHECK))
      and len(singles) >= 4 and all("versionId" in r["query"] for r in singles), log[-300:])
S3["strict"] = False
litter()
S3["deny_delete"] = {STRAY}
rc, log = publish("--s3-delete", "delete", "--yes")
check("a file the service will not delete: reported, the rest erased, exit 1",
      rc == 1 and STRAY in S3["objects"] and ORPHAN not in S3["objects"]
      and "could not delete" in log, log[-400:])
S3["deny_delete"] = set()
rc, log = publish("--s3-delete", "delete", "--yes")

print("\n--- only after the page is saved")
litter()
GH["fail_update"] = True
try:
    rc, log = publish("--s3-delete", "delete", "--yes")
    failed = rc != 0
except pg.GhostError:
    failed = True
GH["fail_update"] = False
check("the page update fails: nothing is deleted",
      failed and {ORPHAN, STRAY} <= set(S3["objects"]))

print("\n=== --list-galleries, through the S3 API ===")
S3["page_size"] = 7                       # so the listing comes back in pages
in_folder = [k for k in S3["objects"] if k.startswith(GALLERY)]
for provider, shown in (("aws", "Amazon S3"), ("b2", "Backblaze B2"), ("s3", "S3-compatible")):
    for strict in (False, True):
        S3["strict"], n = strict, len(S3["requests"])
        rc, log = run("--key", ADMIN_KEY, "--list-galleries", "--s3-upload", "my-gallery/photo-scout",
                      "--s3-endpoint", ENDPOINT, "--s3-provider", provider)
        line = next((ln.split() for ln in log.splitlines() if "]   gallery " in ln), [])
        check(f"{shown}{', strict' if strict else ''}: every file is counted, with its page",
              rc == 0 and shown in log and line[2:3] == ["/gallery/"] and str(len(in_folder)) in line, log[-600:])
        check("only listing", {r["method"] for r in S3["requests"][n:]} == {"GET"}
              and all("list-type" in r["query"] for r in S3["requests"][n:]))
S3["strict"], S3["page_size"] = False, 1000
rc, log = run("--list-galleries", "--s3-upload", "my-gallery/photo-scout", "--s3-endpoint", ENDPOINT,
              "--s3-profile", "gallery")
check("a named profile works, and no Ghost key is needed", rc == 0 and "PSCP..." in log
      and "pages are not checked" in log)
GH["pages"]["renamed"] = dict(GH["pages"].pop("gallery"), slug="renamed")
rc, log = publish("--yes")
check("a rename is recognized through Ghost's own API", rc == 1 and "/renamed/" in log and "RENAMED GALLERY" in log, log[-300:])
GH["pages"]["gallery"] = dict(GH["pages"].pop("renamed"), slug="gallery")
GH["no_listing"] = True
litter()
rc, log = publish("--s3-delete", "soft", "--yes")
check("if the site's pages can't be read, nothing is deleted", rc == 1 and ORPHAN in S3["objects"]
      and "nothing was deleted" in log, log[-300:])
GH["no_listing"] = False
rc, log = publish("--s3-delete", "delete", "--yes")

print("\n--- --s3-check erases its test file outright")
GH["worker"] = "ok"
rc, log = s3check()
check("no test file, and no hidden copy of one, is left behind",
      rc == 0 and not any(k.startswith("photo-scout/_check/psc-check-") and k != NEW_CHECK
                          and k != OLD_CHECK and everything(k)
                          for k in set(S3["objects"]) | set(S3["history"])),
      [k for k in set(S3["objects"]) | set(S3["history"]) if "_check" in k])

shutil.rmtree(WORK, ignore_errors=True)
finish()

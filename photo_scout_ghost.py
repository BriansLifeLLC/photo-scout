#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Brian's Life LLC
# Part of Photo Scout. See the LICENSE file for terms.
"""
photo_scout_ghost.py - publish the Photo Scout shortlist to a Ghost site.

Uploads the shortlisted thumbnails and previews into Ghost's own image storage,
then creates or updates a single Ghost page containing the gallery. Photographs
end up served from your domain by Ghost, with no external image host.

The shortlist is TOP PICK and STRONG. --all-photos adds the MAYBE and LOW
photographs, and --show-hidden the ones you have hidden; each asks first.

With --s3-upload they go to a private S3-compatible bucket instead (Backblaze B2,
Amazon S3 and others), served by the image Worker in worker/ to visitors Ghost
would show the gallery to. photo_scout_s3.py has the details.

    python photo_scout_ghost.py --site https://example.com --dry-run
    python photo_scout_ghost.py --site https://example.com --key ID:SECRET

The key comes from Ghost admin: Settings -> Advanced -> Integrations -> Add custom
integration, then the ADMIN API key (not the Content API key, which is read-only
and cannot upload). It is 89 characters shaped '<24-hex id>:<64-hex secret>'. Set
it as GHOST_ADMIN_KEY instead of passing --key to keep it out of shell history:

    bash/zsh    export GHOST_ADMIN_KEY='<id>:<secret>'
    PowerShell  $env:GHOST_ADMIN_KEY = "<id>:<secret>"

'export' does not exist in PowerShell, and either form lasts only for that
terminal session. README section 12 covers making it permanent.

Reads scores.sqlite3 READ-ONLY. Never modifies the photo library, and never
modifies Ghost's own database - everything goes through the documented Admin API.


THE PATH PROBLEM, AND HOW THIS SOLVES IT
========================================

The local report addresses images as 'thumbs/ab12cd.jpg' and links to originals
as 'file:///D:/Photos/...' or 'file:///home/you/photos/...'. Neither survives
publication:

  * file:// links are meaningless in a visitor's browser AND leak your directory
    layout. They are removed entirely, not rewritten.
  * relative thumb paths point at a folder that only exists on your machine.
  * Ghost decides where an uploaded image lives - the URL embeds the upload
    year and month, e.g. /content/images/2026/08/foo.jpg - so the destination
    cannot be computed in advance. It must be captured from the upload response.

Four rules make the conversion reliable.

1. STABLE PUBLIC IDENTITY
   photo_id = sha256(relative_path_with_forward_slashes)[:16]

   Derived from the path RELATIVE to the library root, so it is identical
   wherever the library happens to sit, and it never exposes
   your filesystem. Same identifier the heart service uses.

2. DETERMINISTIC, COLLISION-PROOF FILENAMES
   psc-<photo_id>-t.jpg  (thumbnail)
   psc-<photo_id>-p.jpg  (preview)

   This matters more than it looks. The library contains DSC_0000.JPG in many
   different folders. Uploading those under their own names would make Ghost
   silently append -1, -2, -3 to deduplicate, and nothing in the response would
   say which folder each came from. Hashed names cannot collide, are computable
   before upload, and give the manifest a reliable key.

3. AN UPLOAD MANIFEST, SO RE-PUBLISHING IS FREE
   publish.sqlite3 records photo_id + kind -> the URL Ghost returned, alongside
   a SHA-256 of the bytes actually uploaded. A second run uploads nothing. If a
   preview is regenerated its hash changes and only that file is re-uploaded.

   Without this, every publish would duplicate every image in Ghost's storage.

   The manifest is deliberately a SEPARATE database from scores.sqlite3, which
   photo_scout.py --reset deletes. Uploads must outlive a rescore.

4. ROOT-RELATIVE URLS IN THE PAGE
   Ghost returns absolute URLs (https://example.com/content/images/...). The
   manifest stores only the path portion, and the page emits /content/images/...
   Same-origin, so it keeps working if the domain ever changes, if the site is
   reached over http during testing, or behind a different hostname.

Responsive sizes (/content/images/size/w600/...) are deliberately NOT used:
Ghost only serves widths declared in the active theme's package.json image_sizes,
and an undeclared width 404s. Uploading thumbnail and preview separately works on
any theme with no theme changes.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import html
import json
import mimetypes
import os
import re
import sqlite3
import sys
import textwrap
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from pathlib import Path
from typing import NamedTuple, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# Reuse the scoring project's helpers rather than duplicating them.
import photo_scout as ps  # noqa: E402
import photo_scout_galleries as gal  # noqa: E402


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# The upload manifest lives beside THIS SCRIPT, not in photo_scout's output
# directory. That directory is deleted wholesale by `photo_scout.py --reset`,
# and losing the manifest would orphan every image already in Ghost and
# re-upload the entire gallery as duplicates.
PUBLISH_DB = "publish.sqlite3"
DEFAULT_SLUG = "photo-scout"
# Blank by default: the gallery is the page, and a heading above it is usually
# just another thing to scroll past. A blank title also hides the theme's whole
# heading band - see resolve_title().
DEFAULT_TITLE = ""

# What Ghost files an untitled page under. Nothing displays it - the heading is
# hidden - but the admin list needs a name, and an empty one is not reliably
# accepted by the API.
UNTITLED_GHOST_TITLE = "Photo Scout Gallery"

# What a link to the gallery itself says underneath its title, in a chat app, a
# search result or a social card. Ghost would otherwise scrape one out of the
# page, which for a gallery is a run of button labels. Deliberately generic:
# this is a community project and the page could be anybody's collection.
# --description overrides it; --description "" leaves whatever Ghost has.
DEFAULT_DESCRIPTION = ("Browse this collection by folder, search it by name, date "
                       "or tag, and open any photograph full size.")
UPLOAD_PREFIX = "psc"               # marks our uploads in Ghost's media library
# Where a --dry-run writes its page when --emit-html names no file. Only a dry
# run ever falls back to this: a real publish writes a local copy only on request.
DRYRUN_HTML = "ghost_dryrun.html"

# Only these verdicts are published, unless --all-photos asks for the rest.
PUBLISH_VERDICTS = ps.SHORTLIST_VERDICTS

JWT_TTL_SECONDS = 300               # Ghost rejects anything longer than 5 minutes

# Python's urllib announces itself as "Python-urllib/3.x", which Cloudflare's
# Browser Integrity Check rejects outright with error 1010 - the request never
# reaches Ghost. Identifying the tool properly is enough in most configurations.
USER_AGENT = "photo-scout-ghost/1.0 (+https://github.com/ - Ghost Admin API client)"


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------

# Shared with photo_scout, which has to recognize the ids in a file saved from a page.
photo_id_for = ps.photo_id_for


def upload_filename(photo_id: str, kind: str) -> str:
    """kind is 'thumb' or 'preview'. Result is safe for any filesystem or CDN."""
    suffix = {"thumb": "t", "preview": "p"}[kind]
    return f"{UPLOAD_PREFIX}-{photo_id}-{suffix}.jpg"


def to_site_relative(url: str) -> str:
    """
    Reduce a Ghost absolute URL to its site-relative path.

    Storing '/content/images/2026/08/psc-abc-p.jpg' rather than the full URL
    means the published page keeps working if the site later moves domain, is
    served over plain http in testing, or sits behind a different hostname.
    """
    parsed = urllib.parse.urlparse(url)
    return parsed.path if parsed.path else url


# ---------------------------------------------------------------------------
# Ghost Admin API
# ---------------------------------------------------------------------------

def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def ghost_jwt(admin_key: str) -> str:
    """
    Build a Ghost Admin API token.

    Ghost's scheme: split the key on ':' into id and hex secret, sign an HS256
    JWT whose header carries kid=id, with claims iat/exp/aud='/admin/'. The
    secret is hex and must be decoded to bytes before signing.

    Implemented with the standard library so this script needs no pyjwt.
    """
    if ":" not in admin_key:
        raise ValueError("Admin API key must look like <id>:<hex secret>")
    key_id, secret_hex = admin_key.split(":", 1)
    try:
        secret = bytes.fromhex(secret_hex)
    except ValueError as exc:
        raise ValueError(f"The secret half of the Admin API key is not hex: {exc}") from None

    now = int(time.time())
    header = {"alg": "HS256", "typ": "JWT", "kid": key_id}
    payload = {"iat": now, "exp": now + JWT_TTL_SECONDS, "aud": "/admin/"}
    signing_input = (
        _b64url(json.dumps(header, separators=(",", ":")).encode())
        + "." +
        _b64url(json.dumps(payload, separators=(",", ":")).encode())
    ).encode("ascii")
    signature = hmac.new(secret, signing_input, hashlib.sha256).digest()
    return signing_input.decode("ascii") + "." + _b64url(signature)


LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]"}


def plaintext_endpoint(url: str) -> bool:
    """
    True when this URL would put a credential on the wire in the clear.

    Loopback is exempt: a tunnel to a Ghost on your own machine is a normal way
    to work, and nothing leaves the host. Everything else over http:// means the
    Admin API key, or the heart admin token, is readable by anything between
    here and the server - and an Admin key is full write access to the site.
    """
    parsed = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
    if parsed.scheme != "http":
        return False
    return (parsed.hostname or "").lower() not in LOOPBACK_HOSTS


class GhostError(RuntimeError):
    pass


class _SameSite(urllib.request.HTTPRedirectHandler):
    """
    Refuses a redirect to another site or down to plain http.

    urllib repeats every header at the new address, so following one would hand
    the Ghost token, or the heart admin token, to whatever is there.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (old.hostname, old.port, old.scheme) != (new.hostname, new.port, new.scheme) \
                and not (old.hostname == new.hostname and new.scheme == "https"):
            raise urllib.error.URLError(
                f"it redirects to {shown(new.scheme, 20)}://{shown(new.netloc, 100)}, and the "
                "key was not sent there. If that address is yours, use it instead")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# For every request that carries a credential.
open_signed = urllib.request.build_opener(_SameSite).open


def _edge_block_hint(code: int, body: str, admin_url: str) -> str:
    """
    Explain the errors that come from a CDN in front of Ghost rather than from
    Ghost itself. These are opaque otherwise - a bare 'error code: 1010' says
    nothing about what to change.
    """
    low = body.lower()
    if "1010" in body or "browser signature" in low:
        return (
            "\n\n  This is Cloudflare, not Ghost - the request never reached your"
            "\n  site. Error 1010 is the Browser Integrity Check rejecting the"
            "\n  client's signature."
            "\n"
            "\n  This script now sends a proper User-Agent, which usually clears it."
            "\n  If you are still seeing 1010, allow the Admin API past the check:"
            "\n"
            "\n    Cloudflare dashboard -> your domain -> Security -> WAF"
            "\n    -> Custom rules -> Create rule"
            "\n      Field: URI Path   Operator: starts with   Value: /ghost/api/"
            "\n      Action: Skip -> Browser Integrity Check (and Bot Fight Mode)"
            "\n"
            "\n  Narrower and safer than disabling the check site-wide, since the"
            "\n  Admin API is already protected by your key."
            "\n"
            "\n  Alternatively point --admin-url at the origin server directly so"
            "\n  the upload bypasses the CDN entirely."
        )
    if code == 403 and ("cloudflare" in low or "cf-ray" in low):
        return ("\n\n  This looks like a Cloudflare block rather than Ghost. Check"
                "\n  Security -> Events in the Cloudflare dashboard to see which"
                "\n  rule fired, then add a Skip rule for /ghost/api/.")
    if code == 413:
        return ("\n\n  The image was rejected as too large. Lower PREVIEW_SIZE in"
                "\n  photo_scout.py and regenerate, or raise the upload limit in"
                "\n  Ghost and any proxy in front of it (nginx client_max_body_size).")
    if code == 401:
        return ("\n\n  Authentication failed. Confirm you copied the ADMIN API key"
                "\n  (it contains a colon), not the Content API key, and that"
                f"\n  {admin_url} is the API URL shown on the integration page.")
    return ""


def social_fields(title: str, description: str) -> dict:
    """
    What a link to the gallery page itself says when it is shared.

    Ghost derives these from the page when they are not set, which for a
    gallery means a title of the right sort and a description made of button
    labels. Set together so the three vocabularies - search results, Open
    Graph, X - cannot drift apart. A blank description leaves every field
    alone, for anyone who would rather write their own in Ghost admin.

    A link to a folder or a photograph is a different matter: those are
    answered per-link by the optional Worker in worker/, which cannot be done
    from here because the address of the thing being shared never reaches
    Ghost.
    """
    if not description:
        return {}
    return {
        "meta_title": title, "meta_description": description,
        "og_title": title, "og_description": description,
        "twitter_title": title, "twitter_description": description,
    }


# Who may open the published gallery, in Ghost's own words, so that what
# --access says is what Ghost admin shows. Ghost enforces it on the server: a
# visitor without access is sent the theme's sign-in prompt instead of the page,
# and never receives the gallery at all.
ACCESS_LEVELS = ("public", "members", "paid", "tiers")
ACCESS_LABELS = {"public": "public", "members": "members only",
                 "paid": "paid members only", "tiers": "specific tiers only"}


def access_fields(access: Optional[str], tier_ids=()) -> dict:
    """
    The page fields that say who may open it, or nothing at all.

    Nothing at all is how a republish without --access leaves an existing
    page's access exactly as it is: a gallery somebody restricted in Ghost admin
    must never be opened up by a routine update.
    """
    if not access:
        return {}
    out = {"visibility": access}
    if access == "tiers":
        out["tiers"] = [{"id": tid} for tid in tier_ids]
    return out


# Ghost's ids are 24 hex characters; this is looser so a future format still
# works, but anything that could carry markup, quotes or a path is refused.
_TIER_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


def shown(text, limit: int = 200) -> str:
    """
    Text from the command line or the site, made safe to print to a terminal.

    Control and formatting characters are dropped, so a tier name cannot carry
    an escape sequence that rewrites the screen or hides part of a message.
    """
    out = "".join(ch for ch in str(text)
                  if unicodedata.category(ch)[0] != "C"
                  and unicodedata.category(ch) not in ("Zl", "Zp"))
    return out if len(out) <= limit else out[:limit] + "..."


def usable_tiers(available: list) -> list:
    """The active tiers with an id that looks like one."""
    return [t for t in available
            if isinstance(t, dict) and t.get("active", True)
            and isinstance(t.get("id"), str) and _TIER_ID.fullmatch(t["id"])]


def resolve_tiers(available: list, wanted: str) -> tuple:
    """
    Turn "Gold, Silver" into Ghost tier ids, matching a tier's name or slug.

    Returns (ids, unknown names). Archived tiers are left out: nobody can join
    one, so restricting a gallery to it would lock everybody out.

    What you type is only ever compared with the site's own tiers; the page is
    sent the ids Ghost itself listed, never the text. A tier whose id does not
    look like one is ignored rather than passed along.
    """
    active = usable_tiers(available)
    ids, unknown = [], []
    for name in (w.strip() for w in wanted.split(",")):
        if not name:
            continue
        hit = next((t for t in active
                    if name.lower() in (str(t.get("slug", "")).lower(),
                                        str(t.get("name", "")).lower())), None)
        if hit is None:
            unknown.append(name)
        elif hit["id"] not in ids:
            ids.append(hit["id"])
    return ids, unknown


class GhostClient:
    """
    Talks to the Ghost Admin API.

    `admin_url` may differ from the public site: Ghost can be configured with a
    separate admin hostname (admin.example.com) while the front end, and every
    image URL it serves, stays on the main domain. Only API calls go to the
    admin host - image paths are stored site-relative, so they resolve correctly
    on the public site regardless of which host returned them.
    """

    def __init__(self, admin_url: str, admin_key: str, timeout: int = 120,
                 user_agent: str = USER_AGENT):
        self.admin_url = admin_url.rstrip("/")
        self.admin_key = admin_key
        self.timeout = timeout
        self.user_agent = user_agent
        self.api = f"{self.admin_url}/ghost/api/admin"

    # -- plumbing ----------------------------------------------------------
    def _auth_header(self) -> str:
        # Minted per request: the token is only valid for five minutes and an
        # upload run can easily outlast that.
        return "Ghost " + ghost_jwt(self.admin_key)

    def _request(self, method: str, path: str, *, data: bytes = None,
                 content_type: str = None, allow_404: bool = False) -> dict:
        url = f"{self.api}{path}"
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", self._auth_header())
        req.add_header("Accept-Version", "v5.0")
        req.add_header("User-Agent", self.user_agent)
        if content_type:
            req.add_header("Content-Type", content_type)
        try:
            with open_signed(req, timeout=self.timeout) as resp:  # nosec B310
                body = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and allow_404:
                return {}          # a legitimate "not there yet", not a failure
            detail = exc.read().decode("utf-8", "replace")
            hint = _edge_block_hint(exc.code, detail, self.admin_url)
            raise GhostError(
                f"{method} {path} -> HTTP {exc.code}\n{detail[:400]}" + hint) from None
        except urllib.error.URLError as exc:
            raise GhostError(
                f"{method} {path} -> could not reach {self.admin_url}: {exc.reason}") from None
        return json.loads(body) if body else {}

    # -- images ------------------------------------------------------------
    def upload_image(self, local: Path, filename: str, ref: str) -> str:
        """Upload one image, returning the absolute URL Ghost assigned it."""
        # A multipart boundary only has to be unique, so the digest is a
        # formatting device; the randomness comes from os.urandom.
        boundary = "----psc" + hashlib.sha1(
            os.urandom(16), usedforsecurity=False).hexdigest()
        mime = mimetypes.guess_type(filename)[0] or "image/jpeg"

        parts: list[bytes] = []

        def field(name: str, value: str):
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'
                f"{value}\r\n".encode("utf-8")
            )

        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
        )
        parts.append(local.read_bytes())
        parts.append(b"\r\n")
        field("purpose", "image")
        # ref comes back in the response; keep it to the opaque id so no folder
        # names are handed to Ghost.
        field("ref", ref)
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))

        payload = b"".join(parts)
        out = self._request("POST", "/images/upload/", data=payload,
                            content_type=f"multipart/form-data; boundary={boundary}")
        try:
            return out["images"][0]["url"]
        except (KeyError, IndexError):
            raise GhostError(f"Unexpected upload response: {json.dumps(out)[:300]}") from None

    # -- pages -------------------------------------------------------------
    def find_page(self, slug: str) -> Optional[dict]:
        """
        Look up the gallery page, or None if it has not been created yet.

        Ghost answers 404 for an unknown slug, which is the expected state on the
        very first publish - so it must not be treated as an error.
        """
        out = self._request("GET", f"/pages/slug/{urllib.parse.quote(slug)}/?formats=lexical",
                            allow_404=True)
        pages = out.get("pages") or []
        return pages[0] if pages else None

    def get_page(self, page_id: str) -> Optional[dict]:
        """A page by the ID Ghost gave it, whatever its slug is now, or None if it is gone."""
        out = self._request("GET", f"/pages/{urllib.parse.quote(page_id, safe='')}/?formats=lexical",
                            allow_404=True)
        pages = out.get("pages") or []
        return pages[0] if pages else None

    def post_at(self, slug: str) -> bool:
        """Whether a post has this slug. Ghost lets a post and a page share one."""
        return bool(self._request("GET", f"/posts/slug/{urllib.parse.quote(slug)}/",
                                  allow_404=True).get("posts"))

    def browse_all(self, resource: str) -> list:
        """Every post or page on the site, in every status, a hundred at a time."""
        found, page = [], 1
        while page and page < 10000:
            out = self._request("GET", f"/{resource}/?limit=100&page={page}"
                                       "&formats=lexical,html")
            batch = out.get(resource)
            found += [x for x in batch if isinstance(x, dict)] if isinstance(batch, list) else []
            page = ((out.get("meta") or {}).get("pagination") or {}).get("next")
        return found

    def list_tiers(self) -> list:
        """The site's membership tiers - free, paid, active and archived."""
        tiers = self._request("GET", "/tiers/?limit=all").get("tiers")
        return [t for t in tiers if isinstance(t, dict)] if isinstance(tiers, list) else []

    def create_page(self, slug: str, title: str, lexical: str, status: str,
                    description: str = "", access: Optional[dict] = None) -> dict:
        body = json.dumps({"pages": [dict({
            "slug": slug, "title": title, "lexical": lexical, "status": status,
        }, **social_fields(title, description), **(access or {}))]}).encode("utf-8")
        # No ?source= parameter. Lexical is Ghost's native storage format, so it
        # is sent as-is; `source` exists only to request conversion FROM html,
        # and passing source=lexical is rejected with a 422 AllowedValues error.
        out = self._request("POST", "/pages/", data=body,
                            content_type="application/json")
        return out["pages"][0]

    def update_page(self, page: dict, title: str, lexical: str, status: str,
                    description: str = "", access: Optional[dict] = None) -> dict:
        # updated_at is Ghost's optimistic-concurrency check; without it the
        # edit is rejected.
        body = json.dumps({"pages": [dict({
            "id": page["id"], "updated_at": page["updated_at"],
            "slug": page["slug"], "title": title, "lexical": lexical, "status": status,
        }, **social_fields(title, description), **(access or {}))]}).encode("utf-8")
        out = self._request("PUT", f"/pages/{page['id']}/", data=body,
                            content_type="application/json")
        return out["pages"][0]


# ---------------------------------------------------------------------------
# Upload manifest
# ---------------------------------------------------------------------------

MANIFEST_SCHEMA = """
CREATE TABLE IF NOT EXISTS uploads (
    photo_id    TEXT NOT NULL,
    kind        TEXT NOT NULL,          -- 'thumb' | 'preview'
    local_sha   TEXT NOT NULL,          -- sha256 of the bytes uploaded
    url_path    TEXT NOT NULL,          -- site-relative, e.g. /content/images/...
    filename    TEXT NOT NULL,
    uploaded_at INTEGER NOT NULL,
    PRIMARY KEY (photo_id, kind)
);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
-- Uploads to an S3-compatible bucket (--s3-upload), kept apart from Ghost's:
-- the same photograph in Ghost and in a bucket are two different files.
CREATE TABLE IF NOT EXISTS s3_uploads (
    dest        TEXT NOT NULL,          -- endpoint|bucket|folder|gallery
    photo_id    TEXT NOT NULL,
    kind        TEXT NOT NULL,          -- 'thumb' | 'preview'
    local_sha   TEXT NOT NULL,
    object_key  TEXT NOT NULL,
    uploaded_at INTEGER NOT NULL,
    PRIMARY KEY (dest, photo_id, kind)
);
"""


class Manifest:
    """
    Remembers what has already been uploaded, so publishing is idempotent.

    Kept apart from scores.sqlite3 on purpose: that database is destroyed by
    photo_scout.py --reset, and losing this one would mean re-uploading the
    entire gallery and leaving orphaned duplicates in Ghost's storage.
    """

    def __init__(self, path: Path):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(MANIFEST_SCHEMA)
        self.galleries = gal.Records(self.conn)
        self.conn.commit()

    def get(self, photo_id: str, kind: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM uploads WHERE photo_id = ? AND kind = ?", (photo_id, kind)
        ).fetchone()

    def put(self, photo_id: str, kind: str, local_sha: str, url_path: str, filename: str):
        self.conn.execute(
            """INSERT INTO uploads (photo_id, kind, local_sha, url_path, filename, uploaded_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(photo_id, kind) DO UPDATE SET
                 local_sha=excluded.local_sha, url_path=excluded.url_path,
                 filename=excluded.filename, uploaded_at=excluded.uploaded_at""",
            (photo_id, kind, local_sha, url_path, filename, int(time.time())),
        )

    def commit(self):
        self.conn.commit()

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM uploads").fetchone()[0]

    def s3_get(self, dest: str, photo_id: str, kind: str) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM s3_uploads WHERE dest = ? AND photo_id = ? AND kind = ?",
            (dest, photo_id, kind)).fetchone()

    def s3_put(self, dest: str, photo_id: str, kind: str, local_sha: str, key: str):
        self.conn.execute(
            """INSERT INTO s3_uploads (dest, photo_id, kind, local_sha, object_key, uploaded_at)
               VALUES (?,?,?,?,?,?)
               ON CONFLICT(dest, photo_id, kind) DO UPDATE SET
                 local_sha=excluded.local_sha, object_key=excluded.object_key,
                 uploaded_at=excluded.uploaded_at""",
            (dest, photo_id, kind, local_sha, key, int(time.time())),
        )


# ---------------------------------------------------------------------------
# Selecting what to publish
# ---------------------------------------------------------------------------

library_root = ps.library_root


class LibraryUnreachable(Exception):
    """The photo library a shortlisted photograph was scored in can't be reached."""

    def __init__(self, folders: list[str]):
        super().__init__(", ".join(folders))
        self.folders = folders


def load_shortlist(scores_db: Path, out_dir: Path, root: Optional[Path] = None,
                   hides: Optional[dict] = None, all_photos: bool = False) -> list[dict]:
    """
    Read the shortlist out of scores.sqlite3 (read-only) and pair each row with
    its local thumbnail and preview files.

    A photograph whose original is no longer where it was scored is left out,
    as the local report leaves it out. Renaming a folder to hide it works the
    same way - its photographs' recorded paths stop existing - so this check is
    what keeps them off the page. It can only be made while the library can be
    reached, so an unreachable one raises LibraryUnreachable rather than
    publishing photographs that may have been hidden. root names the library;
    without it, each row's own is worked out from its recorded paths.

    Photographs hidden in the report, listed in tags.json, are left out with their
    near-duplicates. A tags.json that cannot be read raises TagsUnreadable, for
    the same reason. hides, if given, is filled in with what that did:
    "items" left out, ready to publish if they are asked for, "back" (photo_id to
    paths, for those on the page that were hidden before), and the "hidden" and
    "returned" paths for the record. Choices saved from a page are taken in
    first.

    all_photos takes every verdict, not only the shortlist. Everything above
    still applies.
    """
    uri = f"file:{urllib.parse.quote(str(scores_db))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    rows = conn.execute("SELECT * FROM photos WHERE error IS NULL AND dup_of IS NULL").fetchall()
    every = conn.execute("SELECT path, rel_path, filename, dup_of FROM photos").fetchall()
    conn.close()
    library = ps.load_library(out_dir)
    lib_root = next((lib for lib in map(library_root, every) if lib), None)
    if lib_root:
        ps.follow_tags(out_dir, Path(lib_root), library,
                       {ps.split_virtual_path(r["path"])[0] for r in every})
    ps.import_web_hides(out_dir, every)
    keys = ps.hide_keys(ps.read_tags_file(out_dir))      # raises if it can't be trusted
    was_hidden, returned = ps.load_hide_record(out_dir)

    # Graded here, with the scoring script's settings as they are now, so the
    # page follows a change to them even before photo_scout.py next runs. The
    # database is only read.
    ps.load_calibration(out_dir, quiet=True)
    graded = []
    for r in rows:
        if r["laion_raw"] is None:
            grade = (r["verdict"] or "LOW", r["composite"] or 0.0, r["note"] or "")
        else:
            res = ps.result_from_row(r)
            ps.compose(res)
            grade = (res.verdict, res.composite, res.note)
        if all_photos or grade[0] in PUBLISH_VERDICTS:
            graded.append((r, *grade))
    graded.sort(key=lambda g: -g[2])

    reachable: dict[str, bool] = {}
    missing = 0

    def can_reach(folder: str) -> bool:
        if folder not in reachable:
            try:
                reachable[folder] = Path(folder).exists()
            except OSError:
                reachable[folder] = False
        return reachable[folder]

    tagged = ps.with_near_duplicates(every, keys)
    # What was unhidden on a Ghost page was unhidden on purpose.
    returned = (returned | was_hidden) - tagged - keys - ps.load_unhidden(out_dir)
    hidden_items: list[dict] = []
    back: dict[str, list[str]] = {}

    items = []
    for r, verdict, score, note in graded:
        rel = r["rel_path"] or r["filename"]
        # Hidden or gone from disk: same rule the local report applies, so the
        # published page can never show something the report does not.
        if ps.is_hidden(rel) or ps.is_hidden(r["path"]):
            continue
        # Below the size floor: same rule again. Unknown dimensions are never
        # grounds for dropping a photograph.
        w, h = r["width"], r["height"]
        if w and h and ps.below_size_floor((w, h), ps.MIN_IMAGE_EDGE):
            continue
        # A video frame is judged by its clip, the file actually on disk.
        real_src = r["source_video"] or ps.split_virtual_path(r["path"])[0]
        lib = str(root) if root is not None else (library_root(r) or Path(real_src).anchor)
        if lib and not can_reach(lib):
            continue
        try:
            there = Path(real_src).exists()
        except OSError:
            there = False                   # can't be confirmed, so not published
        if not there:
            missing += 1
            continue
        pid = library.photo_id(rel)
        if r["path"] in returned:
            back[pid] = sorted(ps.with_near_duplicates(every, {r["path"]}))
        # photo_scout names previews with the same hash as thumbnails; only the
        # directory differs.
        stem = ps.thumb_name(r["path"])
        thumb = out_dir / "thumbs" / stem
        preview = out_dir / "previews" / stem
        (hidden_items if r["path"] in tagged else items).append({
            "photo_id": pid,
            # Relative to out_dir, so a locally-emitted preview page can point at
            # the real files on disk instead of at URLs that don't exist yet.
            "thumb_rel": f"thumbs/{stem}" if thumb.exists() else None,
            "preview_rel": f"previews/{stem}" if preview.exists() else None,
            "rel_path": rel,
            "filename": r["filename"],
            "folder": r["folder"] or "",
            "taken_at": r["taken_at"] or "",
            # Pixel dimensions, shown because the score deliberately ignores them.
            "resolution": ps.pretty_resolution(w, h),
            "verdict": verdict,
            "score": round(score, 1),
            "note": note,
            "thumb_local": thumb if thumb.exists() else None,
            "preview_local": preview if preview.exists() else None,
        })
    unreachable = sorted(k for k, ok in reachable.items() if not ok)
    if unreachable:
        raise LibraryUnreachable(unreachable)
    if missing:
        ps.log(f"Left out: {missing} photograph(s) no longer where they were scored "
               "(moved, renamed or deleted).")
    ps.note_moved(keys)
    if hides is not None:
        hides.update(items=hidden_items, back=back, hidden=tagged | keys, returned=returned)
    return items


# ---------------------------------------------------------------------------
# Uploading
# ---------------------------------------------------------------------------

def time_left(took: list[float], left: int) -> str:
    """
    ', about 12 min left', from how long the latest files took.

    Empty until a few have gone up, since the first ones are a poor guide.
    """
    if left <= 0 or len(took) < 6:
        return ""
    seconds = sum(took) / len(took) * left
    if seconds < 60:
        return ", under a minute left"
    minutes = round(seconds / 60)
    h, m = divmod(minutes, 60)
    return f", about {f'{h} h {m} min' if h else f'{m} min'} left"


def upload_all(todo: list[tuple], stats: dict, send) -> None:
    """
    Send every waiting file, with a numbered line and an estimate for each.

    todo holds (item, kind, local path, digest); send() takes the same, uploads
    the file, records it and returns its URL.
    """
    if not todo:
        return
    total = len(todo)
    size = sum(local.stat().st_size for _, _, local, _ in todo)
    ps.log(f"Uploading {total} file{'' if total == 1 else 's'} ({size / 1e6:.1f} MB)")
    # Only the latest, so the estimate follows a connection that changes speed,
    # and an even number, so it holds as many thumbnails as previews.
    took: deque[float] = deque(maxlen=40)
    for n, (item, kind, local, digest) in enumerate(todo, 1):
        started = time.monotonic()
        item[f"{kind}_url"] = send(item, kind, local, digest)
        took.append(time.monotonic() - started)
        stats["uploaded"] += 1
        stats["bytes"] += local.stat().st_size
        what = "thumbnail" if kind == "thumb" else kind
        ps.log(f"  {n} of {total}  {item['filename']} {what}{time_left(took, total - n)}")


def digest_of(item: dict, kind: str, local: Path) -> str:
    """The file's content hash, worked out once a run."""
    if f"{kind}_sha" not in item:
        item[f"{kind}_sha"] = ps.sha256_file(local)
    return item[f"{kind}_sha"]


def upload_size(manifest: Manifest, items: list[dict], store=None, dest: str = "",
                folder: str = "", slug: str = "") -> tuple[int, int, int]:
    """
    (files to send, their bytes, files already there), without sending any. dest
    is the gallery's place in a bucket, '' for Ghost. Without a store, as in a
    dry run, the records say what is there.
    """
    import photo_scout_s3 as s3
    present = store.list_keys(s3.object_key(folder, slug)) if store else None
    send = size = there = 0
    for item in items:
        for kind in ("thumb", "preview"):
            local = item[f"{kind}_local"]
            if local is None:
                continue
            digest = digest_of(item, kind, local)
            if dest and present is not None:
                have = s3.object_key(folder, slug, s3.object_name(item["photo_id"], kind, digest)) in present
            else:
                row = (manifest.s3_get(dest, item["photo_id"], kind) if dest
                       else manifest.get(item["photo_id"], kind))
                have = bool(row and row["local_sha"] == digest)
            if have:
                there += 1
            else:
                send += 1
                size += local.stat().st_size
    return send, size, there


def publish_images(client: Optional[GhostClient], manifest: Manifest,
                   items: list[dict], dry_run: bool) -> dict:
    stats = {"uploaded": 0, "reused": 0, "missing": 0, "bytes": 0, "would_upload": 0}
    todo = []
    for item in items:
        for kind, key in (("thumb", "thumb_local"), ("preview", "preview_local")):
            local = item[key]
            if local is None:
                item[f"{kind}_url"] = None
                stats["missing"] += 1
                continue

            digest = digest_of(item, kind, local)
            have = manifest.get(item["photo_id"], kind)
            if have and have["local_sha"] == digest:
                item[f"{kind}_url"] = have["url_path"]
                stats["reused"] += 1
                continue

            if dry_run:
                # No URL is invented. The local preview page renders from the
                # files on disk, and the published markup is only ever built
                # after a real upload has returned a real path.
                item[f"{kind}_url"] = None
                stats["would_upload"] += 1
                stats["bytes"] += local.stat().st_size
                continue

            todo.append((item, kind, local, digest))

    def send(item, kind, local, digest):
        name = upload_filename(item["photo_id"], kind)
        path = to_site_relative(client.upload_image(local, name, item["photo_id"]))
        manifest.put(item["photo_id"], kind, digest, path, name)
        manifest.commit()
        return path

    upload_all(todo, stats, send)
    return stats


def publish_images_s3(store, manifest: Manifest, items: list[dict], *, dest: str,
                      folder: str, slug: str, base: str, dry_run: bool) -> dict:
    """
    The --s3-upload counterpart of publish_images.

    Each file is named for its content as well as its photograph, so an edited
    photograph gets a new name and the old one can be cached forever without
    going stale. One listing of the gallery's folder up front means a file the
    records say is there, but is not, gets uploaded again - and a file another
    computer already uploaded is recognized rather than sent twice.
    """
    import photo_scout_s3 as s3
    # "keys" is every bucket key the gallery uses, which --s3-delete keeps.
    stats = {"uploaded": 0, "reused": 0, "missing": 0, "bytes": 0, "would_upload": 0,
             "keys": set()}
    present = set() if dry_run else store.list_keys(s3.object_key(folder, slug))
    todo = []
    for item in items:
        for kind, key_local in (("thumb", "thumb_local"), ("preview", "preview_local")):
            local = item[key_local]
            if local is None:
                item[f"{kind}_url"] = None
                stats["missing"] += 1
                continue
            digest = digest_of(item, kind, local)
            name = s3.object_name(item["photo_id"], kind, digest)
            key = s3.object_key(folder, slug, name)
            stats["keys"].add(key)
            url = f"{base}/{slug}/{name}"
            have = manifest.s3_get(dest, item["photo_id"], kind)
            recorded = bool(have and have["local_sha"] == digest and have["object_key"] == key)
            if dry_run:
                item[f"{kind}_url"] = None
                if recorded:
                    stats["reused"] += 1
                else:
                    stats["would_upload"] += 1
                    stats["bytes"] += local.stat().st_size
                continue
            if key in present:
                if not recorded:
                    manifest.s3_put(dest, item["photo_id"], kind, digest, key)
                    manifest.commit()
                item[f"{kind}_url"] = url
                stats["reused"] += 1
                continue
            todo.append((item, kind, local, digest))

    def send(item, kind, local, digest):
        name = s3.object_name(item["photo_id"], kind, digest)
        key = s3.object_key(folder, slug, name)
        store.put_image(key, local)
        manifest.s3_put(dest, item["photo_id"], kind, digest, key)
        manifest.commit()
        return f"{base}/{slug}/{name}"

    upload_all(todo, stats, send)
    return stats


def interactive() -> bool:
    """Whether someone is at a keyboard to answer a question."""
    try:
        return sys.stdin is not None and sys.stdin.isatty()
    except (AttributeError, ValueError):
        return False


STYLES = {"bold": "1", "alert": "33", "done": "1;32"}   # yellow and green show on dark and light


def colors() -> bool:
    """Whether the screen shows color. Never for a file, or with NO_COLOR set."""
    try:
        if os.environ.get("NO_COLOR") or not sys.stdout.isatty():
            return False
        if os.name != "nt":
            return os.environ.get("TERM") != "dumb"
        import ctypes                           # an older Windows console has to be asked
        kernel, mode = ctypes.windll.kernel32, ctypes.c_ulong()
        kernel.GetStdHandle.restype = ctypes.c_void_p
        out = ctypes.c_void_p(kernel.GetStdHandle(-11))
        return bool(kernel.GetConsoleMode(out, ctypes.byref(mode))
                    and kernel.SetConsoleMode(out, mode.value | 4))
    except (AttributeError, ValueError, OSError):
        return False


def show(text: str = "", style: str = "") -> None:
    """A line of the summary: no time in front, and in color where there is any."""
    print(f"\033[{STYLES[style]}m{text}\033[0m" if style and colors() else text, flush=True)
    ps.log_only(text)


def confirm(question: str, assume_yes: bool) -> bool:
    """
    Ask a yes/no question; anything but y or yes is no.

    --yes answers it in advance. With nobody at a keyboard to answer - a
    scheduled task, a script - the answer is no: nothing this guards is ever
    done unconfirmed.
    """
    if assume_yes:
        show(f"{question} yes (--yes)")
        return True
    if not interactive():
        show(f"{question} no - nobody here to answer. Add --yes to answer in advance.")
        return False
    try:
        answer = input(f"{question} [y/N] ")
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


REMOVAL_GROUPS = (("orphans", "image(s) this gallery no longer uses"),
                  ("strays", "file(s) that are not Photo Scout's"),
                  ("leftovers", "leftover --s3-check file(s)"))


def when(modified) -> str:
    """A listing's timestamp in this computer's local time, as a console shows it."""
    try:
        return modified.astimezone().strftime("%Y-%m-%d %H:%M")
    except (AttributeError, ValueError, OSError):
        return ""


def erase_after(b: dict, now: float) -> Optional[str]:
    """When the bucket erases a file soft-deleted at now, or None if that can't be told."""
    if b["versions"] == "off":
        return "erased immediately"
    if b["versions"] == "on" and b["days"] and not b["error"]:
        t = time.localtime(now + b["days"] * 86400)
        return "erased after " + time.strftime("%Y-%m-%d %H:%M", t)
    if b["versions"] == "on" and not b["error"]:
        return "kept until erased"
    return None


def show_removal(plan: dict, b: Optional[dict] = None, names: bool = True) -> None:
    """
    The files --s3-delete covers, grouped. names lists each file soft would
    remove with its size, upload date and, given the bucket's behavior b, when
    its lifecycle rule would erase it if soft-deleted now; otherwise each group
    is a count and a size. Hidden and older copies are only ever a total.
    """
    import photo_scout_s3 as s3
    fate = erase_after(b, time.time()) if (names and b) else None
    for key, label in REMOVAL_GROUPS:
        rows = plan[key]
        if not rows:
            continue
        ps.log(f"  {len(rows)} {label}, {s3.human_bytes(sum(r['size'] for r in rows))}"
               + (":" if names else ""))
        for r in rows if names else ():
            stamp = when(r.get("modified"))
            ps.log(f"      {shown(r['key'], 160)}  {s3.human_bytes(r['size'])}"
                   + (f"  uploaded {stamp}" if stamp else "")
                   + (f"  {fate}" if fate else ""))
    if plan["old"]:
        n, size = s3.plan_size(plan, old=True)
        ps.log(f"  {n} hidden or older copies of files, {s3.human_bytes(size)} - delete and "
               "force erase these too; soft leaves them to the bucket's lifecycle rule")
    if fate and fate.startswith("erased after") and any(plan[k] for k, _ in REMOVAL_GROUPS):
        ps.log("  Times are if soft-deleted now. Lifecycle rules run about once a day, so")
        ps.log("  the erase can come up to a day after the time shown.")


def describe_bucket(store, b: dict) -> None:
    """The bucket's versioning and lifecycle, in plain words."""
    import photo_scout_s3 as s3
    kept = {"on": "keeps old versions", "off": "keeps no versions",
            "unknown": "versioning could not be read"}[b["versions"]]
    ps.log(f"Bucket: {store.bucket} ({s3.PROVIDER_NAMES[store.provider]}) - {kept}")
    if b["versions"] == "off":
        return
    if b["error"]:
        where = {"b2": "Lifecycle Settings for this bucket in the Backblaze web console",
                 "aws": "the bucket's Management tab in the AWS console"}.get(
                     store.provider, "the bucket's lifecycle settings in your provider's console")
        ps.log(f"  Lifecycle: couldn't be read with this key ({shown(b['error'], 80)}).")
        ps.log(f"             See {where}.")
    elif b["days"]:
        scope = ("rule for the whole bucket" if not b["scope"]
                 else f"rule for files under {shown(b['scope'], 60)}")
        ps.log(f"  Lifecycle: older and hidden copies are erased {b['days']} day(s) after "
               "they're hidden")
        ps.log(f"             ({scope})")
    elif b["versions"] == "on":
        ps.log("  Lifecycle: no rule erases older or hidden copies, so they stay, and are")
        ps.log("             billed, until erased")


def soft_words(b: dict) -> tuple[str, str]:
    """What soft does on this bucket: (the options line, the question's ending)."""
    if b["versions"] == "off":
        return ("No versions are kept on this bucket, so soft erases them "
                "immediately, like delete.",
                "This bucket keeps no versions, so this can't be undone.")
    if b["versions"] == "on" and b["days"] and not b["error"]:
        d = b["days"]
        return (f"Remove them recoverably: they can be restored for about {d}-{d + 1} "
                "days, until the lifecycle rule above erases them.",
                "They can be restored until the bucket's lifecycle rule erases them.")
    if b["versions"] == "on" and not b["error"]:
        return ("Remove them recoverably: they can be restored, and stay billed, until "
                "erased - no lifecycle rule here erases them.",
                "They can be restored, and stay billed, until erased.")
    return ("Remove them the bucket's usual way: if it keeps versions, they can be "
            "restored until its lifecycle rule erases them.",
            "If the bucket keeps versions, they can be restored until its lifecycle "
            "rule erases them.")


def show_options(soft_line: str) -> None:
    ps.log("To remove them, publish again with one of:")
    for opt, text in (("soft", soft_line),
                      ("delete", "Erase them now, every version. This can't be undone."),
                      ("force", "Erase them now, even if that's more than half the "
                                "gallery. This can't be undone.")):
        words, line, lines = text.split(), "", []
        for w in words:                       # wrapped beside the option name
            if len(line) + len(w) + 1 > 56 and line:
                lines.append(line)
                line = w
            else:
                line = f"{line} {w}".strip()
        lines.append(line)
        ps.log(f"  --s3-delete {opt:<8}{lines[0]}")
        for more in lines[1:]:
            ps.log(f"  {'':<20}{more}")
    ps.log("Each option asks before doing anything; adding --yes skips the interactive "
           "confirmation prompts and acts immediately. Use with caution")


def removal_plan(s3, store, folder: str, slug: str, in_use: set, mode: Optional[str]) -> dict:
    """
    The plan for this mode. list, delete and force read every version, so
    they can show and erase hidden and older copies; the end-of-run note and
    soft need only the files as they stand. A service that cannot list
    versions still gets a listing - and a delete that says why it cannot
    erase every version.
    """
    if mode in ("list", "delete", "force"):
        try:
            return s3.plan_prune(store, folder, slug, in_use, time.time(), versions=True)
        except s3.S3Error as exc:
            if mode != "list":
                raise s3.S3Error(f"this service could not list file versions, so they "
                                 f"cannot all be erased ({exc}). --s3-delete soft "
                                 "deletes them the bucket's usual way.") from None
            ps.log("NOTE: this service could not list file versions, so hidden and older "
                   "copies are not shown.")
    return s3.plan_prune(store, folder, slug, in_use, time.time())


def run_removal(store, plan: dict, mode: Optional[str], assume_yes: bool,
                dry_run: bool) -> int:
    """
    --s3-delete for one gallery, after it has been published.

    No mode: say how much is unused, if anything, and how to remove it.
    list: show it, what the bucket does with a delete, and the options.
    soft: show it, ask, delete it the bucket's usual way. delete: show it,
    ask, erase every version, older and hidden copies included. Both stop
    with a warning at more than half the gallery; force goes past it.
    """
    import photo_scout_s3 as s3
    n, size = s3.plan_size(plan)
    n_old, size_old = s3.plan_size(plan, old=True)
    where = f"{store.bucket}/{plan['gallery']}"
    if not mode:
        if n:
            tell(f"{n:,} unused file{'' if n == 1 else 's'} ({s3.human_bytes(size)}) in the bucket. Publish "
                 "with --s3-delete to list them, or --s3-delete soft to remove them")
        return 0
    if not n and not (n_old and mode != "soft"):
        ps.log(f"Delete check: nothing in {where} to remove.")
        return 0

    b = store.behavior()
    soft_line, soft_end = soft_words(b)
    if mode == "list":
        ps.log(f"Delete check: {where} - listing only, nothing deleted"
               + (" (dry run)" if dry_run else ""))
        show_removal(plan, b)
        ps.log("")
        describe_bucket(store, b)
        ps.log("")
        show_options(soft_line)
        return 0

    ps.log(f"Delete check: {where}")
    show_removal(plan, b, names=mode == "soft")
    over = s3.prune_guard_tripped(plan)
    gone = len(plan["orphans"]) + len(plan["strays"])
    if over and mode in ("soft", "delete"):
        ps.log(f"WARNING: that is {gone} of the {plan['total']} files in this gallery's "
               "folder - more than half.")
        ps.log("         Nothing was deleted. If that is what you want, publish again "
               "with --s3-delete force.")
        return 0
    half = f" - {gone} of the gallery's {plan['total']}, more than half" if over else ""

    if mode == "soft":
        question = (f"Soft-delete these {n} file(s) ({s3.human_bytes(size)}) from "
                    f"{store.bucket}{half}? {soft_end}")
        if not confirm(question, assume_yes):
            ps.log("Delete: nothing was deleted.")
            return 0
        keys = [r["key"] for g in ("orphans", "strays", "leftovers") for r in plan[g]]
        done, failed = store.delete_many(keys)
        ps.log(f"Delete: soft-deleted {len(done)} file(s). {soft_end}")
    else:
        parts = []
        if n:
            parts.append(f"these {n} file(s) ({s3.human_bytes(size)})")
        if n_old:
            parts.append(f"{n_old} hidden or older copies ({s3.human_bytes(size_old)})")
        # A question for the person at the keyboard; no database is involved.
        question = (f"Permanently delete {', and '.join(parts)} from {store.bucket}{half}? "  # nosec B608
                    "This can't be undone.")
        if not confirm(question, assume_yes):
            ps.log("Delete: nothing was deleted.")
            return 0
        pairs = [(r["key"], v) for g in ("orphans", "strays", "leftovers", "old")
                 for r in plan[g] for v in (r["versions"] or [])]
        done, failed = store.erase_versions(pairs)
        if failed:
            ps.log(f"Delete: erased {len(done)} of the {len(pairs)} versions.")
        else:
            ps.log(f"Delete: erased {n} file(s)" + (f" and {n_old} hidden or older copies"
                                                     if n_old else "") + ", every version.")
    for k, why in failed[:20]:
        ps.log(f"ERROR: could not delete {shown(k, 160)}: {shown(why, 200)}")
    if len(failed) > 20:
        ps.log(f"ERROR: ... and {len(failed) - 20} more could not be deleted")
    return 1 if failed else 0


# ---------------------------------------------------------------------------
# The gallery markup
# ---------------------------------------------------------------------------

# CSS for the host page's own title block, chosen by --title-size. A Ghost theme
# usually gives that block a viewport-scaled band - the default is
# max(12vmin, 64px) above the title - which dwarfs a gallery embedded below it.
#
# The rules are scoped by a .psc-host class the gallery's own script puts on
# <html>, so only a page actually carrying a gallery is affected, and the
# selector works in browsers without :has(). The class names cover the headers
# Ghost's own themes have shipped over the years; an unrecognised theme keeps
# its spacing and nothing breaks.
_HOST_HEADER = ":is(.article-header,.gh-article-header,.post-full-header,.gh-canvas>.post-full-header)"
_HOST_TITLE = ":is(.article-title,.gh-article-title,.post-full-title,.page-title)"

# The folder tiles' color scheme lives in photo_scout, so the published
# page and the local report cannot drift apart on it.
DEFAULT_FOLDER_OUTLINE = ps.DEFAULT_FOLDER_OUTLINE


TITLE_SIZE_CSS = {
    "keep": "",
    "compact": (
        f".psc-host {_HOST_HEADER}{{padding-top:26px!important;"
        f"padding-bottom:10px!important}}\n"
        f".psc-host {_HOST_TITLE}{{font-size:clamp(20px,2.6vw,30px)!important;"
        f"margin:0!important;line-height:1.2!important}}"
    ),
    "hide": f".psc-host {_HOST_HEADER}{{display:none!important}}",
}

GALLERY_CSS = """
<style>
.psc-wrap{--psc-bg:#111;--psc-fg:#e8e8e8;--psc-mut:#9a9a9a;--psc-card:#1b1b1b;--psc-line:#2c2c2c;
  --psc-colw:__COLW__px}
.psc-wrap{background:var(--psc-bg);color:var(--psc-fg);padding:10px 16px;border-radius:12px;
  font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif;box-sizing:border-box;
  color-scheme:dark}
/* Form controls take their text color from the theme around the gallery, not
   from it. Themes commonly set -webkit-text-fill-color on fields inside page
   content, and in Safari and Chrome that property paints the text instead of
   color - so a field could be given our light text color and still draw the
   theme's dark gray on our dark box. currentColor hands the job back to color,
   which is ours, including the colors the on-states use. !important for the
   reason the margins above need it: the theme's selector is not knowable. */
.psc-wrap button,.psc-wrap input,.psc-wrap select,.psc-wrap textarea,
.psc-lb button,.psc-toast button{-webkit-text-fill-color:currentColor!important}
/* The fields have no on-states, so their color is fixed outright. */
.psc-wrap input,.psc-wrap select,.psc-wrap textarea{color:var(--psc-fg)!important;
  caret-color:var(--psc-fg)}
/* A placeholder is text too, and the browser default is too dim on a dark box
   (3.4:1). The page's own muted gray clears 4.5:1 on every field background.
   opacity:1 because Firefox otherwise halves it again. */
.psc-wrap input::placeholder,.psc-wrap textarea::placeholder{
  color:var(--psc-mut)!important;-webkit-text-fill-color:var(--psc-mut)!important;opacity:1}
/* Themes space the children of their content area generously - Ghost's own
   default is max(12vmin,64px), which is a visible hole under a full-width embed
   on a tall screen. !important because those rules are usually more specific
   than anything addressable from here, and the theme's selector is not knowable
   in advance. Only this element is affected. Set with --gap; a negative value
   tucks the gallery up under the page title. */
.psc-wrap.psc-wrap{margin-top:__GAPPX__!important;margin-bottom:__GAPPX__!important}
/* Ghost themes constrain page content to a narrow reading column - typically
   around 720px - which would pin this grid at two columns on any monitor. Break
   out of that column and size against the viewport instead.
   96vw rather than 100vw: 100vw includes the vertical scrollbar, which would
   push the page into horizontal overflow. */
/* Centered with a negative margin, deliberately NOT with translateX(-50%).
   Any ancestor carrying a transform (or filter, perspective, will-change,
   contain) becomes the containing block for position:fixed descendants - which
   would make the lightbox position against this div instead of the viewport,
   so it would not cover the window and would scroll with the page. */
.psc-wrap.psc-bleed{width:min(96vw,__MAXW__px);
  margin-left:calc((100% - min(96vw,__MAXW__px)) / 2)}
@media (max-width:600px){.psc-wrap.psc-bleed{width:100%;margin-left:0;
  border-radius:0;padding:8px 10px}}
/* Sticks to the top so the filters and the search box stay reachable a
   thousand photographs down. The negative margins let its background run to
   the edge of the gallery, so cards scroll under it rather than beside it.
   z-index stays below the lightbox, which is 100 and re-parented to <body>. */
.psc-bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;
  position:sticky;top:0;z-index:5;background:var(--psc-bg);
  margin:0 -16px 14px;padding:10px 16px;border-bottom:1px solid var(--psc-line)}
.psc-bar button,.psc-bar select,.psc-bar input{background:#242424;color:var(--psc-fg);
  border:1px solid #3a3a3a;border-radius:6px;padding:6px 11px;font-size:13px;cursor:pointer}
/* One height for the whole bar, the search box's. A phone keeps its own sizes. */
@media (min-width:601px){.psc-bar button,.psc-bar select{min-height:34px}}
.psc-bar button.on{background:#2f6f4f;border-color:#3f8f68}
.psc-bar input{flex:1;min-width:180px;cursor:text}
.psc-count{color:var(--psc-mut);font-size:12.5px;margin-left:auto}
/* Thumbnail size. A touchscreen has no ctrl+scroll, and pinching zooms the
   whole page rather than reflowing the grid, so the columns get their own
   control. 34px square clears the 24px minimum for a comfortable tap. */
.psc-zoom{display:inline-flex;gap:4px}
.psc-zoom button{min-width:34px;padding:6px 9px;font-size:15px;line-height:1;
  font-variant-numeric:tabular-nums}
/* Dimmer than an enabled button, but still readable: at .35 the label was
   2.8:1 and read as missing rather than unavailable. */
.psc-zoom button[disabled]{opacity:.55;cursor:default}
.psc-foot{color:#858585;font-size:12px;text-align:center;padding:18px 0 4px}
.psc-foot a{color:#9a9a9a;text-decoration:none;border-bottom:1px solid #3a3a3a}
.psc-foot a:hover{color:var(--psc-fg);border-bottom-color:#6a6a6a}
__HEADCSS__
/* min(100%,Npx) stops a single column from overflowing a container narrower
   than the track minimum, which is what produces sideways scroll on phones. */
.psc-grid{display:grid;gap:14px;
  grid-template-columns:repeat(auto-fill,minmax(min(100%,var(--psc-colw)),1fr))}
.psc-card{background:var(--psc-card);border:1px solid var(--psc-line);border-radius:10px;overflow:hidden;
  display:flex;flex-direction:column}
/* The thumbnail is a button, not a bare image: opening a photograph has to be
   possible from the keyboard, and a click handler on an <img> is not. It is
   stripped back to nothing so the card looks exactly as it did. */
.psc-shot{display:block;width:100%;padding:0;border:0;background:none;
  cursor:zoom-in;font:inherit;color:inherit}
.psc-card img{width:100%;aspect-ratio:3/2;object-fit:cover;background:#000;display:block;cursor:zoom-in}
/* Where the keyboard is, on a dark page and on top of a photograph alike: a
   light ring with a dark halo outside it, so it is visible against both.
   :focus-visible, so clicking does not leave a ring behind. */
.psc-wrap :focus-visible,.psc-lb :focus-visible{
  outline:2px solid #f2f6fb;outline-offset:2px;
  box-shadow:0 0 0 4px rgba(0,0,0,.7)}
/* The toolbar is pinned, so a card tabbed to near the top of the window would
   be scrolled under it. This keeps the focused thing in view (WCAG 2.4.11). */
.psc-card,.psc-fold{scroll-margin-top:110px}
.psc-body{padding:9px 11px 11px;flex:1;display:flex;flex-direction:column}
/* What can be done with a photograph sits at the foot of its card, lined up
   across a row of cards however long the text above them runs. */
.psc-acts{display:flex;align-items:center;gap:10px;margin-top:auto;min-height:24px}
.psc-body > :has(+ .psc-acts){margin-bottom:9px}
.psc-note + .psc-acts,.psc-specs + .psc-acts{padding-top:7px;
  border-top:1px solid #2a2a2a}
.psc-acts .psc-hearts{margin:0 0 0 -4px}
.psc-acts .psc-hcount:empty{display:none}
.psc-top{display:flex;justify-content:space-between;align-items:baseline;gap:8px}
.psc-badge{font-size:10px;letter-spacing:.06em;padding:2px 7px;border-radius:99px;font-weight:700}
.psc-TOPPICK{background:#1e5f3f;color:#8ff0bd}
.psc-STRONG{background:#1f4a63;color:#9fd8f5}
.psc-MAYBE{background:#5a4a1c;color:#f0d79a}
.psc-LOW{background:#3a3a3a;color:#b8b8b8}
.psc-name{font-weight:600;font-size:12.5px;word-break:break-all;margin-top:4px}
/* Two muted lines, split by how long each can get. .psc-meta holds the folder:
   one free-text field of unbounded length, so it takes the whole line and
   truncates, with the full name on its title attribute. .psc-specs holds facts
   of predictable width - date, time, dimensions, megapixels - and WRAPS instead
   of clipping, so none of them can be cut off. They shared a line until a long
   folder name was found pushing the date and resolution out of sight. */
.psc-meta{color:#7fc4ff;font-size:11.5px;margin-top:3px;
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
/* A button, since it opens the folder. As wide as its text and no wider, so the
   empty end of the line is not a link. */
.psc-card .psc-meta{display:block;align-self:flex-start;max-width:100%;min-height:24px;padding:0;
  border:0;background:none;text-align:left;cursor:pointer}
.psc-card .psc-meta:hover{text-decoration:underline}
.psc-specs{color:#858585;font-size:11px;margin-top:2px;line-height:1.45;
  font-variant-numeric:tabular-nums}
/* Each fact is atomic: a break may fall between the date and the time, or
   between the dimensions and the megapixel figure, but never through the middle
   of any one of them. A date split over two lines reads as a typo. */
.psc-specs span{white-space:nowrap}
.psc-note{color:#b6b6b6;font-size:12px;margin-top:5px}
.psc-flag{color:#d9a441}
/*TAGS{*/
.psc-tags{display:flex;flex-wrap:wrap;gap:5px;margin-top:8px;align-items:center}
.psc-tag{font-size:11px;padding:3px 7px;border-radius:99px;display:inline-flex;
  align-items:center;gap:5px;line-height:1.35;
  background:var(--tb);color:var(--tf);border:1px solid var(--td)}
.psc-tag button{background:none;border:none;color:inherit;cursor:pointer;
  font-size:13px;line-height:1;padding:0;opacity:.65}
.psc-tag button:hover{opacity:1}
.psc-tagwrap{margin-top:8px;padding-top:8px;border-top:1px solid #2a2a2a}
.psc-taginput{flex:1;min-width:96px;background:#141414;border:1px dashed #3a3a3a;
  color:var(--psc-fg);border-radius:6px;padding:4px 7px;font-size:11.5px;
  font-family:inherit;min-height:24px}
.psc-taginput:focus{border-color:#5a5a5a;border-style:solid}
/*}TAGS*/
/* A container rather than a bare input, so it can hold more than the text. */
.psc-searchwrap{position:relative;flex:1;min-width:220px;display:flex;
  flex-wrap:wrap;gap:5px;align-items:center;background:#242424;
  border:1px solid #3a3a3a;border-radius:6px;padding:4px 7px}
.psc-searchwrap.focus{border-color:#5a7f9a}
.psc-bar .psc-q{flex:1;min-width:110px;background:transparent;border:none;
  padding:2px;font-size:13px;color:var(--psc-fg);min-height:24px}

/*TAGS{*/
.psc-tagmenu{position:absolute;top:calc(100% + 4px);left:0;right:0;z-index:30;
  background:#1d1d1d;border:1px solid #3a3a3a;border-radius:8px;
  max-height:260px;overflow:auto;display:none;
  box-shadow:0 10px 30px rgba(0,0,0,.6);text-align:left}
.psc-tagmenu.open{display:block}
.psc-tagmenu > div{padding:7px 10px;cursor:pointer;font-size:13px;
  display:flex;align-items:center;gap:8px}
.psc-tagmenu > div.sel,.psc-tagmenu > div:hover{background:#2c2c2c}
.psc-tagmenu .psc-cnt{margin-left:auto;color:var(--psc-mut);font-size:11.5px}
.psc-tagmenu .psc-delall{background:none;border:1px solid #4a3a3a;color:#c98a8a;
  border-radius:6px;font-size:11px;line-height:1;padding:4px 7px;cursor:pointer;
  margin-left:6px;flex:0 0 auto}
.psc-tagmenu .psc-delall:hover{background:#3a2626;border-color:#7a4a4a;color:#f0b4b4}
.psc-tagmenu .psc-none{color:var(--psc-mut);cursor:default}
.psc-tagmenu .psc-none:hover{background:transparent}
/*}TAGS*/
.psc-toast{position:fixed;left:50%;bottom:26px;transform:translateX(-50%);
  background:#252525;border:1px solid #3d3d3d;color:#eee;padding:10px 16px;
  border-radius:8px;font-size:13px;opacity:0;pointer-events:none;
  transition:opacity .18s;max-width:78vw;z-index:2147483100}
.psc-toast.show{opacity:1}
/* The bar itself stays click-through; only an action button inside is clickable. */
.psc-toast button{pointer-events:auto;margin-left:12px;background:#333;
  border:1px solid #555;color:#eee;border-radius:6px;padding:3px 9px;
  font-size:12px;cursor:pointer}
.psc-hearts{display:flex;align-items:center;gap:6px;margin-top:8px}
.psc-heart{background:none;border:none;cursor:pointer;font-size:17px;line-height:1;
  padding:2px 4px;filter:grayscale(1) opacity(.45);transition:filter .12s,transform .1s}
.psc-heart:hover{transform:scale(1.15)}
.psc-heart.on{filter:none}
.psc-heart[disabled]{cursor:default;opacity:.3}
.psc-hcount{color:var(--psc-mut);font-size:12px;font-variant-numeric:tabular-nums;
  min-width:1ch}
/* Until the first read from the service lands, the row is not shown at all -
   better nothing than a row of zeros that might be wrong. */
.psc-hearts.psc-pending{visibility:hidden}
/* display:none rather than visibility:hidden - a bar button must not leave a
   gap in the row while the counts are still on their way. */
.psc-bar .psc-likedonly.psc-pending{display:none}
.psc-hidden{display:none!important}
.psc-lb{position:fixed;inset:0;width:100%;height:100vh;height:100dvh;
  overscroll-behavior:contain;touch-action:none;
  background:rgba(0,0,0,.94);z-index:2147483000;display:none;
  align-items:center;justify-content:center}
.psc-lb.open{display:flex}
/* The overlay and the toast are moved out to <body>, beyond the gallery, so
   they would otherwise take the theme's font - a serif, on many themes. They
   get the gallery's own instead; buttons do not inherit a font by default. */
.psc-lb{font:14px/1.5 -apple-system,Segoe UI,Roboto,sans-serif}
.psc-toast{font-family:-apple-system,Segoe UI,Roboto,sans-serif}
.psc-lb button,.psc-toast button{font-family:inherit}
.psc-lb img{max-width:96vw;max-height:92vh;max-height:92dvh;object-fit:contain}
.psc-lb .x{position:absolute;top:14px;right:20px;color:#ddd;font-size:30px;cursor:pointer;
  background:none;border:none;z-index:2}
.psc-nav{position:absolute;top:50%;transform:translateY(-50%);background:rgba(0,0,0,.45);
  border:1px solid rgba(255,255,255,.18);color:#eee;font-size:26px;line-height:1;
  width:52px;height:76px;border-radius:10px;cursor:pointer;z-index:2;
  display:flex;align-items:center;justify-content:center}
.psc-nav:hover{background:rgba(0,0,0,.75)}
.psc-prev{left:14px} .psc-next{right:14px}
/* Play and the counter travel together at the foot of the overlay, so the
   slideshow costs one control rather than a new row of them. */
.psc-lbfoot{position:absolute;bottom:16px;left:50%;transform:translateX(-50%);
  display:flex;align-items:center;gap:8px;z-index:2}
.psc-count-lb{color:#bbb;font-size:12.5px;background:rgba(0,0,0,.45);
  padding:4px 12px;border-radius:99px;font-variant-numeric:tabular-nums}
.psc-play{background:rgba(0,0,0,.45);border:1px solid rgba(255,255,255,.18);
  color:#eee;font-size:12px;line-height:1;width:34px;height:26px;border-radius:99px;
  cursor:pointer;display:flex;align-items:center;justify-content:center}
.psc-play:hover{background:rgba(0,0,0,.75)}
/* The slideshow's speed, as a pill that steps through a few presets on each
   press: one small control rather than a slider, which would fight the
   sideways swipe that changes photographs. */
.psc-speed{background:rgba(0,0,0,.45);border:1px solid rgba(255,255,255,.18);
  color:#eee;font-size:12px;line-height:1;min-width:40px;height:26px;padding:0 9px;
  border-radius:99px;cursor:pointer;font-variant-numeric:tabular-nums}
.psc-speed:hover{background:rgba(0,0,0,.75)}
/* The outgoing photograph, held on top of the new one for the length of a
   cross-fade. Absolutely positioned so it keeps its own shape while it goes,
   rather than being resized to the shape of the one arriving. */
.psc-lb .psc-fade{position:absolute;inset:0;margin:auto;z-index:1;opacity:0;
  pointer-events:none;transition:opacity .45s}
/* While a slideshow runs, everything but the photograph gets out of the way
   after a few still seconds, and comes back on the first movement, tap or
   key. Focus keeps it up: the keyboard must never land on something invisible. */
.psc-lb .x,.psc-lb .psc-nav,.psc-lb .psc-cap,.psc-lb .psc-dims-lb,
.psc-lb .psc-lbfoot,.psc-lb .psc-link-lb,.psc-lb .psc-hearts-lb{transition:opacity .35s}
.psc-lb.psc-idle{cursor:none}
.psc-lb.psc-idle .x,.psc-lb.psc-idle .psc-nav,.psc-lb.psc-idle .psc-cap,
.psc-lb.psc-idle .psc-dims-lb,.psc-lb.psc-idle .psc-lbfoot,
.psc-lb.psc-idle .psc-link-lb,.psc-lb.psc-idle .psc-hearts-lb{
  opacity:0;pointer-events:none}
.psc-lb.psc-idle:has(:focus-visible) .x,.psc-lb.psc-idle:has(:focus-visible) .psc-nav,
.psc-lb.psc-idle:has(:focus-visible) .psc-cap,
.psc-lb.psc-idle:has(:focus-visible) .psc-dims-lb,
.psc-lb.psc-idle:has(:focus-visible) .psc-lbfoot,
.psc-lb.psc-idle:has(:focus-visible) .psc-link-lb,
.psc-lb.psc-idle:has(:focus-visible) .psc-hearts-lb{opacity:1;pointer-events:auto}
/* Someone who has asked the system for less motion gets a plain cut. */
@media (prefers-reduced-motion:reduce){
  .psc-lb .psc-fade{transition:none}
}
.psc-cap{position:absolute;top:16px;left:20px;color:#ccc;font-size:12.5px;
  background:rgba(0,0,0,.45);padding:4px 12px;border-radius:99px;z-index:2;
  max-width:60vw;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* Its own pill under the caption rather than appended to it: a long file name
   would otherwise run into the ellipsis and take the resolution with it, and
   this is the view where knowing the pixel dimensions actually matters. */
.psc-dims-lb{position:absolute;top:45px;left:20px;color:#9a9a9a;font-size:11.5px;
  background:rgba(0,0,0,.45);padding:3px 12px;border-radius:99px;z-index:2;
  white-space:nowrap;font-variant-numeric:tabular-nums}
.psc-dims-lb:empty{display:none}
/* Bottom right, clear of the heart on the left and the count in the middle,
   and shaped like both of them - but in the same blue as the gallery's own
   link button, since it does the same job. Kept part translucent so it does
   not sit on the photograph as a solid block. */
.psc-link-lb{position:absolute;bottom:14px;right:20px;z-index:2;color:#dce9fb;
  background:rgba(28,53,89,.62);border:1px solid rgba(106,166,232,.75);
  border-radius:99px;padding:5px 14px;font-size:12.5px;cursor:pointer}
.psc-link-lb:hover{background:rgba(28,53,89,.92);border-color:#8fbef2}
.psc-hearts-lb{position:absolute;bottom:14px;left:20px;z-index:2;margin:0;
  background:rgba(0,0,0,.45);padding:5px 14px;border-radius:99px}
.psc-hearts-lb .psc-heart{font-size:20px}
.psc-hearts-lb .psc-hcount{color:#ddd;font-size:13px;
  font-variant-numeric:tabular-nums}
@media (max-width:600px){.psc-nav{width:44px;height:64px;font-size:22px}
  .psc-prev{left:6px} .psc-next{right:6px} .psc-cap{max-width:50vw}
  /* Hearts, Play, the speed, the counter and the link button do not fit on one
     row of a phone: centered, the middle group ran into the link button. It
     rides one row up instead, clear of both corners. */
  .psc-lbfoot{bottom:56px}}

/* iOS Safari zooms the entire page when a text field smaller than 16px takes
   focus, and there is no way to ask it not to without disabling pinch for the
   whole site. Sizing the field up is the only fix that does not cost the
   visitor something. Touch pointers only, so the desktop bar stays compact. */
@media (pointer:coarse){
  .psc-bar input,.psc-bar select,.psc-bar .psc-q{font-size:16px}
}

/* ---- folder galleries --------------------------------------------------
   Two buttons welded into one control, so they read as a pair of states rather
   than two unrelated actions. The active one picks up .on from the bar's own
   rule, which is more specific than anything here and so stays in charge of
   the color. */
.psc-views{display:inline-flex}
.psc-views button{border-radius:0;margin:0}
.psc-views button:first-child{border-radius:6px 0 0 6px}
/* The two share an edge by overlapping it rather than dropping one border, so
   whichever is active can sit on top and show its outline all the way round. */
.psc-views button:last-child{border-radius:0 6px 6px 0;margin-left:-1px}
.psc-views button.on{position:relative;z-index:1}

/* Each group of toggles has its own color when active, so a glance tells you
   which view you are in, which rating band is on, and whether Liked is
   filtering - rather than one green for all three questions. Manila for the
   view, matching the folder tiles; the familiar green for the bands; rose for
   Liked, after the heart. Text on each clears 7:1, or 4.8:1 for the green. */
.psc-bar .psc-views button.on{background:#54452a;border-color:#b09468;color:#f5e9d0}
.psc-bar .psc-likedonly.on{background:#732c40;border-color:#c2607a;color:#ffe0e7}

/*HIDE{*/
.psc-shows{display:inline-flex}
.psc-shows button{border-radius:0;margin:0}
.psc-shows button:first-child{border-radius:6px 0 0 6px}
.psc-shows button:last-child{border-radius:0 6px 6px 0;margin-left:-1px}
.psc-bar .psc-shows button.on{position:relative;z-index:1;background:#23435c;
  border-color:#5a8fb5;color:#dcedf9}
.psc-hide{display:inline-flex;align-items:center;gap:6px;min-height:24px;
  color:#b6b6b6;font-size:12px;cursor:pointer}
.psc-hide input{margin:0;width:15px;height:15px}
.psc-acts .psc-hide + .psc-hearts{margin:0 -4px 0 auto}
.psc-card.psc-hid{border-color:#7a4a4a}
.psc-card.psc-hid .psc-shot{opacity:.45}
.psc-card.psc-hid .psc-name::before{content:"HIDDEN";display:inline-block;font-size:10px;
  letter-spacing:.06em;font-weight:700;padding:1px 7px;margin-right:6px;
  border-radius:99px;background:#5c2a2a;color:#f5b8b8}
/* With only the hidden ones showing, every card is one: nothing needs marking. */
.psc-onlyhid .psc-card.psc-hid{border-color:var(--psc-line)}
.psc-onlyhid .psc-card.psc-hid .psc-shot{opacity:1}
.psc-onlyhid .psc-card.psc-hid .psc-name::before{display:none}
/*}HIDE*/
/* The index shares the photo grid's column track, so a tile is exactly as wide
   as a card and the two views line up when you switch between them. */
/* Only the outline is colored, and it comes from --folder-outline via
   folder_palette(). The card behind it is the page's own, so the tiles sit in
   the same family as every other panel and the text on them keeps the colors
   it has everywhere else. Change the flag, not this. */
.psc-folders{display:none;grid-gap:14px;gap:14px;--psc-tab:13px;
  --psc-fold-line:__FOLDLINE__;--psc-fold-line-hover:__FOLDLINEHOVER__;
  /* The tab hangs above each tile, so the rows need that much more between
     them or the tab of one row overlaps the tile above it. */
  row-gap:calc(14px + var(--psc-tab));
  grid-template-columns:repeat(auto-fill,minmax(min(100%,var(--psc-colw)),1fr))}
.psc-view-folders .psc-folders{display:grid}
.psc-view-folders .psc-grid{display:none}
/* Inside a folder the index goes away and the ordinary grid comes back. */
.psc-view-folders.psc-open .psc-folders{display:none}
.psc-view-folders.psc-open .psc-grid{display:grid}

/* Shaped like a folder: a tab up on the left, then the body. The tab is a
   pseudo-element rather than markup, so the tile stays one button with one
   label and nothing extra for a screen reader to read out.

   flex-column rather than block: a button centers its contents vertically by
   default, which leaves a gap above the mosaic on any tile shorter than its
   row and stops the covers lining up across the grid. */
.psc-fold{background:var(--psc-card);border:1px solid var(--psc-fold-line);
  border-radius:0 10px 10px 10px;cursor:pointer;text-align:left;
  padding:0;color:inherit;font:inherit;width:100%;position:relative;
  margin-top:var(--psc-tab);
  display:flex;flex-direction:column;align-items:stretch}
/* The tab ends exactly where the body's top edge does, covering that edge so
   the two read as one piece of card. border-box, so the height means the same
   thing whatever box-sizing rule the theme applies to everything: any taller
   and the tab's side lines run on into the body. */
.psc-fold::before{content:'';position:absolute;left:-1px;top:calc(-1px - var(--psc-tab));
  width:46%;max-width:150px;box-sizing:border-box;height:calc(var(--psc-tab) + 1px);
  background:var(--psc-card);border:1px solid var(--psc-fold-line);
  border-bottom:none;border-radius:8px 8px 0 0;
  /* One more pixel of card below the tab, inset from its side lines. At a zoom
     that is not a whole number the tab's edge rounds to a pixel boundary and
     can stop a fraction short of covering the line beneath it; this covers
     that fraction without lengthening the tab's own sides. */
  box-shadow:0 2px 0 -1px var(--psc-card)}
/* Inset, so a margin of the folder's own card shows around the photographs and
   they read as prints sitting inside it rather than as the folder itself. The
   overflow has to live here rather than on the tile: on the tile it would clip
   the tab away. */
.psc-fold > .psc-mosaic{margin:6px 6px 0;border-radius:5px;overflow:hidden}
/* Only the edge catches the light. Lifting the whole card would make the tile
   flash, which is a lot of movement for a hover. */
.psc-fold:hover,.psc-fold:hover::before{border-color:var(--psc-fold-line-hover)}
.psc-fold:focus-visible{outline:2px solid #3f8f68;outline-offset:2px}
/* Four thumbnails in one tile, on the same 3:2 footprint a single card image
   uses.

   minmax(0,1fr) rather than 1fr on every track, and min-width/min-height:0 on
   the images. A plain 1fr is minmax(auto,1fr), and that auto floor is the
   image's own min-content size - so one portrait photograph stretches its row
   to the full height of the photograph, the aspect-ratio above is overruled,
   and the tile grows to several times the height of its neighbors. Zeroing
   the floor is what lets object-fit:cover crop instead. */
/* The gap and the loading placeholder are the tile's own card showing between
   the prints, rather than black, so the four read as four rather than as one
   grid with lines drawn on it. */
.psc-mosaic{display:grid;gap:2px;aspect-ratio:3/2;overflow:hidden;
  background:var(--psc-card);
  grid-template-columns:minmax(0,1fr) minmax(0,1fr);
  grid-template-rows:minmax(0,1fr) minmax(0,1fr)}
.psc-mosaic img{width:100%;height:100%;min-width:0;min-height:0;
  object-fit:cover;display:block;background:var(--psc-card)}
/* No cell is ever taller than it is wide, whatever shape the photographs are:
   a portrait frame is cropped to a landscape window rather than given a tall
   one to sit in. One fills the tile, two stack as full-width bands, three put
   the odd one along the bottom. */
.psc-mosaic.n1 img{grid-column:1/3;grid-row:1/3}
.psc-mosaic.n2 img{grid-column:1/3}
.psc-mosaic.n3 img:nth-child(3){grid-column:1/3}
/* Two lines, then an ellipsis. Folder names here run to eighty characters and
   a tile that grew to fit one would drag its whole row with it; the full name
   is on the title attribute. This is the same bargain .psc-meta strikes on a
   card, for the same reason. */
.psc-foldname{font-weight:600;font-size:13px;padding:9px 11px 0;
  overflow-wrap:anywhere;display:-webkit-box;-webkit-line-clamp:2;
  line-clamp:2;-webkit-box-orient:vertical;overflow:hidden}
/* margin-top:auto pins the count to the bottom of the tile, so the counts
   across a row sit on one line however the names above them wrapped. */
.psc-foldmeta{color:var(--psc-mut);font-size:11.5px;
  padding:3px 11px 11px;
  margin-top:auto;display:flex;align-items:baseline;gap:8px}
/* The folder's likes, pushed to the right. Empty and invisible until somebody
   has actually liked something in there - a row of zeroes would be noise, and
   a gallery published without a heart service must look untouched by it. */
.psc-fhearts{margin-left:auto;flex:none;font-variant-numeric:tabular-nums}
.psc-fhearts:empty{display:none}
/* Inside a gallery, a card whose folder is just the gallery's own name has
   nothing to add by repeating it. A card from a merged subfolder keeps its
   label, because there the folder still says something. */
.psc-view-folders.psc-open .psc-card[data-samefolder="1"] .psc-meta{display:none}
/* The header that replaces the index once a folder is open. */
.psc-crumb{display:none;align-items:center;flex-wrap:wrap;gap:10px;margin:0 0 12px}
.psc-view-folders.psc-open .psc-crumb{display:flex}
.psc-crumb h3{margin:0;font-size:15px;font-weight:600;overflow-wrap:anywhere}
/* The way back belongs to the folders view, so it wears the same tan as the
   view button that is switched on - the two are the same idea in two places. */
.psc-crumb .psc-back{background:#54452a;color:#f5e9d0;border:1px solid #b09468;
  border-radius:6px;padding:6px 11px;font-size:13px;cursor:pointer;flex:none}
.psc-crumb .psc-back:hover{background:#6a5636;border-color:#cbb187}
.psc-crumbn{color:var(--psc-mut);font-size:12.5px;margin-left:auto;flex:none}
/* Copy link is the one control here that does something for somebody else, so
   it carries its own accent rather than the gray of the way back. Blue is the
   complement of the folders' tan and is the furthest the page can get from the
   bands' green and the hearts' crimson at the same time, so none of the four
   reads as another; a state on this page is tan, green or crimson, and this is
   the only one that means "do something". */
.psc-crumb .psc-link{background:#1c3559;color:#dce9fb;border:1px solid #6aa6e8;
  border-radius:6px;padding:6px 11px;font-size:13px;cursor:pointer;flex:none}
.psc-crumb .psc-link:hover{background:#254473;border-color:#8fbef2}
/* Shown instead of the tiles when a search matches nothing anywhere. */
.psc-empty{display:none;color:var(--psc-mut);padding:26px 2px;text-align:center}

/* Narrow screens. These must come after the rules they override: a media query
   carries no extra specificity, so a base rule declared later would win. */
@media (max-width:600px){
  /* On a 390px phone the gutter, not the column width, is what keeps a third
     column off the screen: three 115px columns need 361px at 8px, 373px at 14. */
  .psc-grid{gap:8px}
  .psc-folders{gap:8px;row-gap:calc(8px + var(--psc-tab))}
  .psc-bar{margin-left:-10px;margin-right:-10px;padding:6px 10px;gap:6px}
  /* A tighter bar on a phone, where it is pinned over the photographs. The
     buttons keep a comfortable height for a thumb; the saving comes from the
     padding around them and from the rows they wrap onto. */
  .psc-bar button{padding:5px 8px;font-size:12.5px}
  .psc-bar .psc-zoom button{min-width:30px;font-size:14px}
  /* A 60% basis puts the search box on a row of its own with the count
     beside it, rather than letting it squeeze in after the buttons. */
  .psc-searchwrap{flex:1 1 60%;min-width:0;padding:2px 7px}
  .psc-bar .psc-q{min-width:0}
  .psc-bar select{padding:4px 8px}
  /* The count sits beside the search box instead of on a row of its own. It
     follows the search in the markup, so giving both the same order keeps
     them together; the other controls follow on the next row. */
  .psc-searchwrap,.psc-count{order:1}
  .psc-sort,.psc-zoom{order:2}
/*HIDE{*/
  .psc-savehid{order:2}
/*}HIDE*/
/*TAGS{*/
  .psc-save,.psc-load{order:2}
  /* Gives way, so the sort, both tag buttons and the zoom share one row. */
  .psc-bar .psc-sort{flex:1 1 90px;min-width:0}
/*}TAGS*/
  .psc-count{font-size:11.5px}
}
</style>
"""

GALLERY_JS = r"""
<script>
(function(){
  var root = document.currentScript.closest('.psc-wrap') ||
             document.querySelector('.psc-wrap');
  if (!root) return;
  // Photographs behind the image Worker need a pass first. Asked for once,
  // before a single image is requested, then renewed while the page stays
  // open, so a long visit never outlives it. Everything else starts at once.
  var PASS = root.dataset.pass || '', passTimer = null, passFailed = 0;
  function getPass(){
    return fetch(PASS + '?from=' + encodeURIComponent(location.pathname),
                 {credentials: 'same-origin', cache: 'no-store'})
      .then(function(r){
        if (!r.ok) { passFailed = r.status; return; }
        passFailed = 0;
        return r.json().then(function(j){
          var ttl = Math.max(60, Math.min(86400, Number(j && j.ttl) || 3600));
          clearTimeout(passTimer);
          passTimer = setTimeout(getPass, ttl * 800);
        });
      })
      .catch(function(){ passFailed = passFailed || 1; });
  }
  if (PASS && window.fetch) getPass().then(start, start); else start();

  function start(){
  // Lets the stylesheet reach the host page's title block without affecting
  // any other page on the site.
  document.documentElement.classList.add('psc-host');
  var RAW = JSON.parse(root.querySelector('.psc-data').textContent);
  // Photographs in one list, gallery names in another, each photograph holding
  // the index of its own. Everything below works on DATA exactly as it did when
  // the payload was a bare array.
  var DATA = RAW.p, GROUPS = RAW.g;
  var grid = root.querySelector('.psc-grid');
  var folders = root.querySelector('.psc-folders');
  var crumb = root.querySelector('.psc-crumb');
  var crumbN = crumb.querySelector('.psc-crumbn');
  var emptyEl = root.querySelector('.psc-empty');
  // Which gallery is open, as an index into GROUPS, or -1 for the index itself.
  var openGroup = -1;
  var lb = root.querySelector('.psc-lb'), lbImg = lb.querySelector('img');
  // Re-parent the overlay to <body>. position:fixed resolves against the
  // nearest ancestor with a transform/filter/perspective rather than against
  // the viewport, and a Ghost theme may apply one anywhere above us. Hanging it
  // off body removes that whole class of breakage.
  if (lb.parentNode !== document.body) document.body.appendChild(lb);
  var query = '', likedOnly = false;
  // The ratings picked. None means all of them.
  var bands = [], bandBtns = root.querySelectorAll('.psc-bar button[data-band]');
  function setBands(list){
    // Every rating picked is the same as All.
    bands = list.length < bandBtns.length - 1 ? list : [];
    bandBtns.forEach(function(b){
      var on = b.dataset.band === 'all' ? !bands.length : bands.indexOf(b.dataset.band) >= 0;
      b.classList.toggle('on', on);
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
    });
  }
  // Empty when the gallery was published without --hearts-url, in which case
  // no heart button is rendered at all.
  var HEARTS_API = root.dataset.hearts || '';
  // The overlay's own heart row, and the hook the hearts client fills in. Both
  // stay null when no heart service is configured.
  var lbHearts = lb.querySelector('.psc-hearts-lb');
  var paintLbHeart = null;
  // Which photograph the overlay is showing, or '' when it is closed.
  function lbOpenOn(){
    if (!lb.classList.contains('open') || cur < 0 || !order.length) return '';
    var p = DATA[order[cur]];
    return p ? p.id : '';
  }

/*TAGS{*/
  function hue(s){var h=0;s=s.toLowerCase();
    for(var i=0;i<s.length;i++)h=(h*31+s.charCodeAt(i))>>>0;
    return Math.round((h*137.508)%360);}

/*}TAGS*/
  var MONTHS = ['January','February','March','April','May','June','July',
                'August','September','October','November','December'];
  // '2026-08-24 14:03:22' -> 'August 24, 2026 \u00b7 14:03'. Anything malformed
  // renders as nothing rather than as a half-formed date. The time is dropped
  // when the camera did not record one; the date is never invented.
  function prettyDate(iso){
    if (!iso || iso.length < 10) return '';
    var y = +iso.slice(0,4), m = +iso.slice(5,7), d = +iso.slice(8,10);
    if (!(y >= 1900 && y <= 2200 && m >= 1 && m <= 12 && d >= 1 && d <= 31)) return '';
    var out = MONTHS[m-1] + ' ' + d + ', ' + y;
    if (iso.length >= 16) {
      var hh = +iso.slice(11,13), mi = +iso.slice(14,16);
      if (hh >= 0 && hh <= 23 && mi >= 0 && mi <= 59)
        out += ' \u00b7 ' + (hh < 10 ? '0' : '') + hh + ':' + (mi < 10 ? '0' : '') + mi;
    }
    return out;
  }

  // ---- the model -----------------------------------------------------------
  // What the filters run on. The grid is built from this on demand - a folder's
  // cards only come into existence when somebody opens that folder - so
  // filtering, counting and the folder index all answer from here rather than
  // from whatever happens to be in the DOM. A library of ten thousand
  // photographs therefore costs the same to open as one of five hundred.
  //
  // Everything searchable in one string: file name, folder, every date form,
  // the rating band and the written feedback, so 'wyoming', 'August 2011',
  // '2011-06', 'top pick' and 'moody landscape' all find photographs.
  // Lowercased here and the query is lowercased on input, so every search is
  // case-insensitive in both directions.
/*TAGS{*/
  //
  // Tags are NOT baked in: they change while the page is open, and apply()
  // reads TAGBLOB for them instead.
/*}TAGS*/
  var SEARCH = DATA.map(function(p){
    return ((p.n||'') + ' ' + (p.f||'') + ' ' + (p.fr||'') + ' ' + (p.d||'') +
            ' ' + prettyDate(p.d) + ' ' + (p.r||'') + ' ' + (p.v||'') + ' ' +
            (p.note||'') + ' ' + (p.w||'')).toLowerCase();
  });
  // 1 where the photograph passes the current filters. Written by apply(), read
  // by everything that has to count, cover or order a folder.
  var MATCH = new Uint8Array(DATA.length);
  // Heart tallies by photo_id, held outside the DOM so a folder nobody has
  // opened still contributes its likes to the index.
  var HEARTS = {};
  // Filled in by the hearts client, so cards built later still get painted.
  var paintNewCardHearts = null;

  function buildCard(i){
    var p = DATA[i];
    var c = document.createElement('div');
    c.className = 'psc-card';
    var pd = prettyDate(p.d);
    c.dataset.verdict = p.v;
    c.dataset.search = SEARCH[i];
    c.dataset.idx = i;
    c.dataset.group = p.g;
    // Whether this card's folder label is simply the gallery it sits in, so
    // the stylesheet can drop it once you are already inside that gallery.
    if ((p.f || '') === GROUPS[p.g]) c.dataset.samefolder = '1';
    c.dataset.name = p.n || '';
    c.dataset.folder = p.f || '';
    c.dataset.date = p.d || '';
    c.dataset.score = p.s;
    c.dataset.photoId = p.id;

    if (p.th) {
      var im = document.createElement('img');
      im.loading = 'lazy'; im.src = p.th; im.alt = '';
      // A button, so the keyboard can open a photograph too. The image itself
      // is decorative here: the button is named for it, and the file name is
      // printed underneath either way.
      var shot = document.createElement('button');
      shot.type = 'button'; shot.className = 'psc-shot';
      shot.setAttribute('aria-label', 'Open ' + (p.n || 'photograph'));
      shot.appendChild(im);
      shot.addEventListener('click', function(){ navPhoto(i); });
      c.appendChild(shot);
    }
    var b = document.createElement('div'); b.className = 'psc-body';
    var top = document.createElement('div'); top.className = 'psc-top';
    var badge = document.createElement('span');
    badge.className = 'psc-badge psc-' + p.v.replace(/[^A-Z]/g,'');
    badge.textContent = p.v;
    var sc = document.createElement('span'); sc.textContent = p.s;
    sc.style.cssText = 'font-variant-numeric:tabular-nums;font-weight:700';
    top.appendChild(badge); top.appendChild(sc); b.appendChild(top);

    var nm = document.createElement('div'); nm.className='psc-name';
    nm.textContent = p.n || ''; b.appendChild(nm);
    // The folder alone on its line. It is the only unbounded field, so it is
    // the only one allowed to truncate; the title shows it in full on hover.
    if (p.f){
      var mt = document.createElement('button');
      mt.type = 'button'; mt.className = 'psc-meta';
      mt.addEventListener('click', function(){ navWholeFolder(p.g); });
      mt.textContent = p.f;
      mt.title = p.f;
      b.appendChild(mt);
    }
    // Split back into individual facts so the line can wrap between them and
    // never through one. prettyDate and the resolution share a separator, so a
    // single split recovers all four.
    var specs = [pd, p.r || ''].filter(Boolean).join(' \u00b7 ').split(' \u00b7 ');
    if (specs[0]){
      var sp = document.createElement('div'); sp.className = 'psc-specs';
      specs.forEach(function(fact, k){
        if (k) sp.appendChild(document.createTextNode(' \u00b7 '));
        var s = document.createElement('span');
        s.textContent = fact;
        sp.appendChild(s);
      });
      b.appendChild(sp);
    }
    if (p.note || p.w){
      var nt=document.createElement('div'); nt.className='psc-note';
      nt.textContent = p.note || '';
      if (p.w){
        nt.appendChild(document.createTextNode(' \u00b7 '));
        var fl=document.createElement('span'); fl.className='psc-flag';
        fl.textContent=p.w; nt.appendChild(fl);
      }
      b.appendChild(nt);
    }

    // What can be done with this photograph, in one row under everything else.
    var acts = document.createElement('div'); acts.className = 'psc-acts';
/*HIDE{*/
    var hl = document.createElement('label'); hl.className = 'psc-hide';
    var hx = document.createElement('input'); hx.type = 'checkbox';
    hx.setAttribute('aria-label', 'Hide ' + (p.n || 'this photograph'));
    hx.addEventListener('change', function(){ setHidden(i, hx.checked); });
    hl.appendChild(hx); hl.appendChild(document.createTextNode('hide'));
    acts.appendChild(hl);
/*}HIDE*/
/*TAGS{*/
    // Editable tag row. Chips are painted in renderCardTags once TAGS has been
    // merged with whatever this visitor stored last time.
    var tw = document.createElement('div');
    tw.className = 'psc-tags psc-tagwrap';
    var ti = document.createElement('input');
    ti.className = 'psc-taginput'; ti.type = 'text';
    ti.autocomplete = 'off'; ti.spellcheck = false;
    ti.placeholder = 'add tag, comma or Enter';
    // A placeholder is not a name: it disappears as soon as anything is
    // typed, and is not reliably read out in the first place.
    ti.setAttribute('aria-label', 'Add a tag to ' + (p.n || 'this photograph'));
    tw.appendChild(ti);
    b.appendChild(tw);

/*}TAGS*/
    // Heart button and its tally. Hidden until the service answers, and left
    // hidden for good if it never does.
    if (HEARTS_API) {
      var hrow = document.createElement('div');
      hrow.className = 'psc-hearts psc-pending';
      var hb = document.createElement('button');
      hb.className = 'psc-heart'; hb.type = 'button';
      hb.dataset.photoId = p.id; hb.textContent = '\u2764\ufe0f';
      hb.title = 'Like this photograph';
      // Without this the button is announced as the emoji's own name.
      hb.setAttribute('aria-label', 'Like ' + (p.n || 'this photograph'));
      hb.setAttribute('aria-pressed', 'false');
      var hc = document.createElement('span');
      hc.className = 'psc-hcount';
      hrow.appendChild(hb); hrow.appendChild(hc);
      acts.appendChild(hrow);
    }
    if (acts.firstChild) b.appendChild(acts);

    c.appendChild(b);
/*TAGS{*/
    renderCardTags(c);
    wireTagInput(c);
/*}TAGS*/
    if (HEARTS[p.id] != null) c.dataset.hearts = HEARTS[p.id];
    return c;
  }

  // idx -> the card element, once it has been built. Sparse on purpose.
  var cardFor = new Array(DATA.length);
  // The cards that currently exist, in the order the grid shows them.
  function builtCards(){ return [].slice.call(grid.children); }

  // Build whatever is missing from a list of indices and hand back the new
  // elements. Everything downstream - hearts, the sort order - is applied
  // to them here, so a card built on the thousandth click is indistinguishable
  // from one built at load.
  function ensureCards(list){
    var made = [], frag = null;
    for (var k = 0; k < list.length; k++){
      var i = list[k];
      if (cardFor[i]) continue;
      var c = buildCard(i);
      cardFor[i] = c;
      if (!frag) frag = document.createDocumentFragment();
      frag.appendChild(c);
      made.push(c);
    }
    if (frag) grid.appendChild(frag);
    if (made.length && paintNewCardHearts) paintNewCardHearts(made);
    return made;
  }

  var ALLIDX = null;
  function allIdx(){
    if (!ALLIDX){
      ALLIDX = new Array(DATA.length);
      for (var i = 0; i < DATA.length; i++) ALLIDX[i] = i;
    }
    return ALLIDX;
  }

  // The cards the current view actually needs. The folder index needs none at
  // all: it is drawn from the model, and opening a folder is what brings that
  // folder's photographs into the page.
  function ensureView(){
    var list = view === 'all' ? allIdx()
             : (openGroup >= 0 ? byGroup[openGroup] : null);
    if (list && ensureCards(list).length) sortCards(photoSort);
  }

  var counter = root.querySelector('.psc-count');

/*HIDE{*/
  // ---- hiding, with --show-hidden ------------------------------------------
  // The page carries what was hidden when it was published. Changes made here
  // are kept in this browser until the save button downloads them for Photo Scout,
  // which works from them on its next run. photo_id to true (hide) or false.
  var HID_KEY = 'psc-hidden:' + location.pathname, CHANGED = Object.create(null);
  try {
    var kept = JSON.parse(localStorage.getItem(HID_KEY) || '{}');
    DATA.forEach(function(p){
      // One the page has since caught up with is finished with. Otherwise it
      // would overrule a later choice made somewhere else.
      if (typeof kept[p.id] === 'boolean' && kept[p.id] !== !!p.h) CHANGED[p.id] = kept[p.id];
    });
    localStorage.setItem(HID_KEY, JSON.stringify(CHANGED));
  } catch (e) {}
  var showsEl = root.querySelector('.psc-shows');
  var visBtn = root.querySelector('.psc-showvis'), hidBtn = root.querySelector('.psc-showhid');
  // One button saves everything there is to save: the tags as well, if this page
  // has them. Photo Scout takes the hidden part and leaves the tags alone.
  var saveHid = root.querySelector('.psc-savehid'), SAVE_AS = saveHid.textContent;
  var seeVis = true, seeHid = false;
  function isHid(p){ return p.id in CHANGED ? CHANGED[p.id] : !!p.h; }
  function markShows(){
    var n = DATA.filter(isHid).length;
    showsEl.style.display = n ? '' : 'none';
    if (!n){ seeVis = true; seeHid = false; }
    hidBtn.textContent = 'Hidden (' + n + ')';
    [[visBtn, seeVis], [hidBtn, seeHid]].forEach(function(b){
      b[0].classList.toggle('on', b[1]);
      b[0].setAttribute('aria-pressed', b[1] ? 'true' : 'false');
    });
    root.classList.toggle('psc-onlyhid', seeHid && !seeVis);
    saveHid.textContent = SAVE_AS + (Object.keys(CHANGED).length ? ' *' : '');
  }
  // Switching off the only one on turns the other on.
  visBtn.onclick = function(){ var v = seeVis; seeVis = !v; seeHid = v || seeHid; apply(); };
  hidBtn.onclick = function(){ var h = seeHid; seeHid = !h; seeVis = h || seeVis; apply(); };
  function setChoices(next){
    CHANGED = next;
    try { localStorage.setItem(HID_KEY, JSON.stringify(CHANGED)); } catch (e) {}
    apply();
  }
  function setHidden(i, on){
    var p = DATA[i];
    if (on === !!p.h) delete CHANGED[p.id]; else CHANGED[p.id] = on;
    try { localStorage.setItem(HID_KEY, JSON.stringify(CHANGED)); } catch (e) {}
    apply();
    toast((on ? 'Hidden: ' : 'No longer hidden: ') + (p.n || 'photograph') +
          '. Press ' + SAVE_AS + ' when you are done.', 'Undo', function(){ setHidden(i, !on); });
  }
  saveHid.onclick = function(){
    var out = {hidden: [], unhidden: []}, some = false;
/*TAGS{*/
    for (var k in TAGS) if (TAGS[k].length){ out[k] = TAGS[k]; some = true; }
/*}TAGS*/
    for (var id in CHANGED) out[CHANGED[id] ? 'hidden' : 'unhidden'].push(id);
    if (!some && !out.hidden.length && !out.unhidden.length){
      toast('Nothing has changed since this page was published'); return; }
    var a = document.createElement('a');
    a.href = URL.createObjectURL(new Blob([JSON.stringify(out, null, 2)],
                                          {type:'application/json'}));
    a.download = 'psc-web-hidden.json';
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(function(){ URL.revokeObjectURL(a.href); }, 2000);
    toast('psc-web-hidden.json downloaded. Put it in the Photo Scout output folder.');
  };
/*}HIDE*/

/*TAGS{*/
  // ---- tagging ------------------------------------------------------------
  // Everything here lives in the visitor's own browser. Nothing is sent to
  // Ghost, and tags are keyed by photo_id, so no path from the photographer's
  // disk is ever published.
  //
  // They are kept under the gallery's own name, which stays the same when the
  // page is renamed in Ghost. A local copy has no name and goes by its address.
  var NAME = root.getAttribute('data-psc-name');
  var STORE_KEY = 'psc-tags:' + (NAME || location.pathname);
  var TAGS = {}, storageWorks = true;
  function readTags(key){
    try {
      var saved = JSON.parse(localStorage.getItem(key) || '{}'), out = {};
      for (var k in saved) if (Array.isArray(saved[k])) out[k] = saved[k];
      return out;
    } catch (e) { return {}; }
  }
  try {
    if (NAME && localStorage.getItem(STORE_KEY) === null){
      // The first time, bring in tags saved under the page's address, then any
      // under addresses it had before.
      var paths = (root.getAttribute('data-psc-was') || '').split(' ').filter(Boolean)
        .map(function(slug){ return location.pathname.replace(/[^\/]+\/?$/, slug + '/'); });
      [location.pathname].concat(paths).forEach(function(path){
        var had = readTags('psc-tags:' + path);
        DATA.forEach(function(p){ if (had[p.id] && !TAGS[p.id]) TAGS[p.id] = had[p.id]; });
      });
      localStorage.setItem(STORE_KEY, JSON.stringify(TAGS));
    } else TAGS = readTags(STORE_KEY);
  } catch (e) {}

  // The searchable form of each photograph's tags, kept alongside TAGS so the
  // filter can read them for photographs whose cards do not exist yet.
  // Pipe-delimited so a chip cannot match a substring: "Lake" must not match
  // "Lake Photos". A pipe can never appear in a tag.
  var TAGBLOB = {};
  function reblob(id){
    var t = TAGS[id];
    if (t && t.length) TAGBLOB[id] = '|' + t.join('|').toLowerCase() + '|';
    else delete TAGBLOB[id];
  }
  function reblobAll(){
    TAGBLOB = {};
    for (var k in TAGS) reblob(k);
  }
  reblobAll();

/*}TAGS*/
  var toastEl = root.querySelector('.psc-toast') ||
                document.body.appendChild(document.createElement('div'));
  toastEl.className = 'psc-toast';
  // Same reasoning as the lightbox: an ancestor transform would capture a
  // position:fixed child, so the toast hangs off <body>.
  if (toastEl.parentNode !== document.body) document.body.appendChild(toastEl);
  var toastTimer = null;
  function toast(msg, actionLabel, onAction){
    toastEl.textContent = msg;
    if (actionLabel && onAction){
      var bt = document.createElement('button');
      bt.type = 'button'; bt.textContent = actionLabel;
      bt.onclick = function(){ toastEl.classList.remove('show'); onAction(); };
      toastEl.appendChild(bt);
    }
    toastEl.classList.add('show');
    clearTimeout(toastTimer);
    // An Undo that vanishes in two seconds is not an Undo.
    toastTimer = setTimeout(function(){ toastEl.classList.remove('show'); },
                            (actionLabel && onAction) ? 9000 : 2400);
  }

/*TAGS{*/
  function persist(){
    // Empty lists are pruned rather than stored: otherwise every photograph the
    // visitor merely looked at would leave an entry behind.
    for (var k in TAGS) if (!TAGS[k] || !TAGS[k].length) delete TAGS[k];
    try { localStorage.setItem(STORE_KEY, JSON.stringify(TAGS)); }
    catch (e) {
      if (storageWorks){
        storageWorks = false;
        toast('This browser will not store tags - use "Save tags" before closing');
      }
    }
  }

  // Letters, digits, space, underscore and hyphen only. This is what keeps a
  // tag from ever being anything but text - it can hold no markup to inject.
  function cleanTag(raw){
    return (raw || '').replace(/[^A-Za-z0-9 _-]/g, '')
                      .replace(/\s+/g, ' ').trim().slice(0, 40);
  }
  function tagsFor(id){ return TAGS[id] || (TAGS[id] = []); }
  function allTags(){
    var seen = {}, out = [];
    for (var k in TAGS) TAGS[k].forEach(function(t){
      var l = t.toLowerCase();
      if (!(l in seen)) { seen[l] = t; out.push(t); }
    });
    return out.sort(function(a,b){ return a.localeCompare(b); });
  }
  function tagCount(name){
    var n = name.toLowerCase(), c = 0;
    for (var k in TAGS)
      if (TAGS[k].some(function(t){ return t.toLowerCase() === n; })) c++;
    return c;
  }
  function paint(el, name){
    var h = hue(name);
    el.style.setProperty('--tb','hsl('+h+' 58% 24%)');
    el.style.setProperty('--tf','hsl('+h+' 85% 82%)');
    el.style.setProperty('--td','hsl('+h+' 50% 38%)');
  }
  function makeChip(name, title, onRemove){
    var el = document.createElement('span');
    el.className = 'psc-tag';
    paint(el, name);
    el.appendChild(document.createTextNode(name));   // text, never innerHTML
    if (onRemove){
      var x = document.createElement('button');
      x.type = 'button'; x.textContent = '\u00d7'; x.title = title || '';
      x.onclick = function(ev){ ev.stopPropagation(); onRemove(); };
      el.appendChild(x);
    }
    return el;
  }

  function renderCardTags(card){
    var id = card.dataset.photoId;
    var list = card.querySelector('.psc-tags');
    var input = list.querySelector('.psc-taginput');
    [].slice.call(list.querySelectorAll('.psc-tag')).forEach(function(n){ n.remove(); });
    tagsFor(id).forEach(function(name){
      var chip = makeChip(name, 'remove tag', function(){
        TAGS[id] = tagsFor(id).filter(function(t){ return t !== name; });
        if (!TAGS[id].length) delete TAGS[id];
        persist(); renderCardTags(card); refreshTagUI();
      });
      list.insertBefore(chip, input);
    });
    reblob(id);
    card.dataset.tags = TAGBLOB[id] || '';
  }

  function addTagToCard(card, raw){
    var name = cleanTag(raw);
    if (!name) return false;
    var cur = tagsFor(card.dataset.photoId);
    if (cur.some(function(t){ return t.toLowerCase() === name.toLowerCase(); }))
      return false;
    cur.push(name);
    cur.sort(function(a,b){ return a.localeCompare(b); });
    persist(); renderCardTags(card); refreshTagUI();
    return true;
  }

  function wireTagInput(card){
    var input = card.querySelector('.psc-taginput');
    input.addEventListener('keydown', function(e){
      if (e.key === 'Enter' || e.key === ','){
        e.preventDefault(); addTagToCard(card, input.value); input.value = '';
      } else if (e.key === 'Backspace' && !input.value){
        var cur = tagsFor(card.dataset.photoId);
        if (cur.length){
          cur.pop();
          if (!cur.length) delete TAGS[card.dataset.photoId];
          persist(); renderCardTags(card); refreshTagUI();
        }
      } else if (e.key === 'Escape'){ input.value = ''; input.blur(); }
    });
    input.addEventListener('input', function(){
      if (input.value.indexOf(',') >= 0){
        var parts = input.value.split(','), tail = parts.pop();
        parts.forEach(function(p){ addTagToCard(card, p); });
        input.value = cleanTag(tail);
      }
    });
    // Catches the half-typed tag people leave behind when they click away.
    input.addEventListener('blur', function(){
      if (input.value.trim()){ addTagToCard(card, input.value); input.value = ''; }
    });
  }

/*}TAGS*/
/*TAGS{*/
  // ---- the tag search ------------------------------------------------------
  var selected = [];
  var chipBox = root.querySelector('.psc-chips');
  var menu = root.querySelector('.psc-tagmenu');
/*}TAGS*/
  var searchWrap = root.querySelector('.psc-searchwrap');
  var qEl = root.querySelector('.psc-q');

/*TAGS{*/
  function renderChips(){
    chipBox.textContent = '';
    selected.sort(function(a,b){ return a.localeCompare(b); });
    selected.forEach(function(name){
      chipBox.appendChild(makeChip(name, 'remove from search', function(){
        selected.splice(selected.indexOf(name), 1);
        renderChips(); apply();
      }));
    });
  }
  function selectTag(name){
    if (!selected.some(function(t){ return t.toLowerCase() === name.toLowerCase(); }))
      selected.push(name);
    qEl.value = '';
    clearTimeout(qTimer); qTimer = null; query = '';
    closeMenu(); renderChips(); apply();
  }

  var menuItems = [], menuIdx = -1;
  function closeMenu(){ menu.classList.remove('open'); menuItems = []; menuIdx = -1; }
  function openMenu(term){
    var t = (term || '').trim().toLowerCase();
    var chosen = selected.map(function(x){ return x.toLowerCase(); });
    var matches = allTags().filter(function(n){
      return chosen.indexOf(n.toLowerCase()) < 0 &&
             (!t || n.toLowerCase().indexOf(t) >= 0);
    });
    menu.textContent = '';
    menuItems = matches.slice(0, 40);
    menuIdx = menuItems.length ? 0 : -1;
    if (!menuItems.length){
      if (!t){ closeMenu(); return; }
      var d0 = document.createElement('div');
      d0.className = 'psc-none';
      d0.textContent = 'No tag matches - still searching everything else';
      menu.appendChild(d0);
      menu.classList.add('open');
      return;
    }
    menuItems.forEach(function(name, i){
      var d = document.createElement('div');
      if (i === menuIdx) d.className = 'sel';
      d.appendChild(makeChip(name, null, null));
      var c = document.createElement('span');
      c.className = 'psc-cnt';
      var n = tagCount(name);
      c.textContent = n + (n === 1 ? ' photo' : ' photos');
      d.appendChild(c);
      var del = document.createElement('button');
      del.className = 'psc-delall'; del.type = 'button'; del.textContent = 'remove';
      del.title = 'Remove "' + name + '" from every photo that carries it';
      // mousedown, not click: the row selects on mousedown, so the button has to
      // intercept the same event or the tag would be picked before it is deleted.
      del.onmousedown = function(e){ e.preventDefault(); e.stopPropagation();
                                     removeTagEverywhere(name); };
      d.appendChild(del);
      d.onmousedown = function(e){ e.preventDefault(); selectTag(name); };
      menu.appendChild(d);
    });
    menu.classList.add('open');
  }
  function moveMenu(delta){
    if (!menuItems.length) return;
    menuIdx = (menuIdx + delta + menuItems.length) % menuItems.length;
    [].slice.call(menu.children).forEach(function(c, i){
      c.classList.toggle('sel', i === menuIdx); });
    var el = menu.children[menuIdx];
    if (el && el.scrollIntoView) el.scrollIntoView({block: 'nearest'});
  }

  // A tag survives as long as ONE photograph still carries it, and that
  // photograph may be hidden by the band buttons or the search, so deleting
  // every chip you can see is not always enough to retire a tag.
  function removeTagEverywhere(name){
    var needle = name.toLowerCase();
    var n = tagCount(name);
    if (!n){ refreshTagUI(); return; }
    var scope = n === 1 ? 'the 1 photo that uses it'
                        : 'all ' + n + ' photos that use it';
    if (!confirm('Delete the tag "' + name + '" from ' + scope + '?\n\n' +
                 'This includes photos hidden by the current filters.')) return;
    var before = JSON.stringify(TAGS), hit = 0;
    Object.keys(TAGS).forEach(function(k){
      var kept = TAGS[k].filter(function(t){ return t.toLowerCase() !== needle; });
      if (kept.length !== TAGS[k].length) hit++;
      if (kept.length) TAGS[k] = kept; else delete TAGS[k];
    });
    persist(); reblobAll();
    builtCards().forEach(function(c){ renderCardTags(c); });
    refreshTagUI();
    toast('Removed "' + name + '" from ' + hit + (hit === 1 ? ' photo' : ' photos'),
          'Undo', function(){
      var restored = JSON.parse(before);
      Object.keys(TAGS).forEach(function(k){ delete TAGS[k]; });
      for (var k in restored) TAGS[k] = restored[k];
      persist(); reblobAll();
      builtCards().forEach(function(c){ renderCardTags(c); });
      refreshTagUI();
      toast('Put "' + name + '" back');
    });
  }

  function refreshTagUI(){
    // A tag can leave the gallery entirely; drop it from the search too.
    var live = allTags().map(function(t){ return t.toLowerCase(); });
    for (var i = selected.length - 1; i >= 0; i--)
      if (live.indexOf(selected[i].toLowerCase()) < 0) selected.splice(i, 1);
    renderChips();
    if (menu.classList.contains('open')) openMenu(qEl.value);
    apply();
  }

/*}TAGS*/
  qEl.addEventListener('focus', function(){
    searchWrap.classList.add('focus');
/*TAGS{*/
    openMenu(qEl.value);
/*}TAGS*/
  });
  qEl.addEventListener('blur', function(){
    searchWrap.classList.remove('focus');
/*TAGS{*/
    setTimeout(closeMenu, 120);
/*}TAGS*/
  });
  qEl.addEventListener('keydown', function(e){
/*TAGS{*/
    if (e.key === 'ArrowDown'){ e.preventDefault(); moveMenu(1); }
    else if (e.key === 'ArrowUp'){ e.preventDefault(); moveMenu(-1); }
    else if (e.key === 'Enter'){
      if (menuIdx >= 0 && menuItems[menuIdx]){ e.preventDefault(); selectTag(menuItems[menuIdx]); }
    } else if (e.key === 'Backspace' && !qEl.value && selected.length){
      selected.pop(); renderChips(); apply();
    }
    if (e.key === 'Escape') closeMenu();
/*}TAGS*/
    if (e.key === 'Escape'){ qEl.value = ''; searchNow(''); }
  });
  // Clicking the padding around the input should focus it, as a single box would.
  searchWrap.addEventListener('mousedown', function(e){
    if (e.target === searchWrap) { e.preventDefault(); qEl.focus(); } });

/*TAGS{*/
  var saveBtn = root.querySelector('.psc-save');
  if (saveBtn) saveBtn.onclick = function(){
    var blob = new Blob([JSON.stringify(TAGS, null, 2)], {type:'application/json'});
    var a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = 'psc-web-tags.json';
    document.body.appendChild(a); a.click(); a.remove();
    setTimeout(function(){ URL.revokeObjectURL(a.href); }, 2000);
    toast('psc-web-tags.json downloaded');
  };

  // Load tags: a file saved earlier takes the place of what is here, with Undo.
  function setTags(next){
    Object.keys(TAGS).forEach(function(k){ delete TAGS[k]; });
    for (var k in next) TAGS[k] = next[k];
    persist(); reblobAll();
    builtCards().forEach(function(c){ renderCardTags(c); });
    refreshTagUI();
  }
  function loadTags(text, name){
    var raw = null;
    try { raw = JSON.parse(text); } catch (e) {}
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)){
      toast(name + ' is not a tags file'); return; }
    var next = {}, hit = 0, other = 0;
    var known = {}; DATA.forEach(function(p){ known['k' + p.id] = 1; });
    Object.keys(raw).forEach(function(id){
      // From a page made with --show-hidden: which photographs were hidden, not anybody's tags.
      if (id === 'hidden' || id === 'unhidden') return;
      if (!Array.isArray(raw[id]) || !raw[id].length) return;
      if (!known['k' + id]){ other++; return; }
      var seen = {}, list = [];
      raw[id].forEach(function(t){
        t = typeof t === 'string' ? cleanTag(t) : '';
        if (t && !seen['k' + t.toLowerCase()]){ seen['k' + t.toLowerCase()] = 1; list.push(t); }
      });
      if (list.length){ next[id] = list.sort(function(a,b){ return a.localeCompare(b); }); hit++; }
    });
    var choices = null;
/*HIDE{*/
    if (Array.isArray(raw.hidden) && Array.isArray(raw.unhidden)){
      choices = {};
      DATA.forEach(function(p){
        var on = raw.hidden.indexOf(p.id) >= 0;
        if ((on || raw.unhidden.indexOf(p.id) >= 0) && on !== !!p.h) choices[p.id] = on; });
    }
/*}HIDE*/
    if (!hit && !choices){
      toast(other ? 'None of the photographs in ' + name + ' are on this page'
                  : 'No tags in ' + name);
      return;
    }
    var before = JSON.parse(JSON.stringify(TAGS));
    var beforeChoices = null;
/*HIDE{*/
    beforeChoices = choices && JSON.parse(JSON.stringify(CHANGED));
    if (choices && Object.keys(CHANGED).length && !allTags().length &&
        !confirm('Replace what you have hidden here with the choices in ' + name + '?')) return;
/*}HIDE*/
    if (allTags().length && !confirm('Replace the ' + (choices ? 'tags and hidden photographs'
                                     : 'tags') + ' on this page with the ones in ' +
                                     name + '?')) return;
/*HIDE{*/
    if (choices) setChoices(choices);
/*}HIDE*/
    setTags(next);
    toast('Tags loaded for ' + hit + (hit === 1 ? ' photo' : ' photos') +
          (other ? ', ' + other + ' not on this page' : ''),
          'Undo', function(){
/*HIDE{*/
            if (beforeChoices) setChoices(beforeChoices);
/*}HIDE*/
            setTags(before); toast('Put the earlier tags back'); });
  }
  var loadBtn = root.querySelector('.psc-load');
  if (loadBtn) loadBtn.onclick = function(){
    var f = document.createElement('input');
    f.type = 'file'; f.accept = '.json,application/json';
    // In the page while the picker is open: Safari can discard one that is not.
    f.style.display = 'none'; root.appendChild(f);
    f.oncancel = function(){ f.remove(); };
    f.onchange = function(){
      var file = f.files[0]; f.remove();
      if (file) file.text().then(function(t){ loadTags(t, file.name); });
    };
    f.click();
  };
/*}TAGS*/
  // Two passes, and the split is the point. The first runs over the model and
  // decides what matches; it touches no elements, so it costs the same whether
  // one card has been built or ten thousand. The second only walks the cards
  // that actually exist, which in the folder index is none at all.
  function apply(){
    var n = 0, folderOpen = (view === 'folders' && openGroup >= 0);
/*HIDE{*/
    markShows();
/*}HIDE*/
/*TAGS{*/
    // Lowercased and wrapped once rather than once per photograph.
    var chips = selected.map(function(t){ return '|' + t.toLowerCase() + '|'; });
/*}TAGS*/
    for (var i = 0; i < DATA.length; i++){
      var p = DATA[i];
      var ok = (!bands.length || bands.indexOf(p.v) >= 0);
/*HIDE{*/
      if (ok) ok = isHid(p) ? seeHid : seeVis;
/*}HIDE*/
/*TAGS{*/
      var tagged = TAGBLOB[p.id] || '';
      // Selected tags are ORed: each chip widens the results rather than
      // narrowing them, so two tags show every photograph carrying either.
      if (ok && chips.length){
        ok = false;
        for (var j = 0; j < chips.length; j++)
          if (tagged.indexOf(chips[j]) >= 0){ ok = true; break; }
      }
/*}TAGS*/
      // Composes with everything else: Top picks + Liked shows top picks that
      // someone has liked, not one or the other.
      if (ok && likedOnly) ok = (HEARTS[p.id] || 0) > 0;
      if (ok && query) ok = SEARCH[i].indexOf(query) >= 0
/*TAGS{*/
                            || tagged.indexOf(query) >= 0
/*}TAGS*/
                            ;
      // An open folder is the last word: whatever the filters allow, nothing
      // from another gallery appears, and the lightbox arrows - which walk
      // whatever is visible - therefore stop at the folder's edges.
      if (ok && folderOpen && p.g !== openGroup) ok = false;
      MATCH[i] = ok ? 1 : 0;
      if (ok) n++;
    }
    var live = grid.children;
    for (var k = 0; k < live.length; k++){
      live[k].classList.toggle('psc-hidden', !MATCH[+live[k].dataset.idx]);
/*HIDE{*/
      var gone = isHid(DATA[+live[k].dataset.idx]);
      live[k].classList.toggle('psc-hid', gone);
      live[k].querySelector('.psc-hide input').checked = gone;
/*}HIDE*/
    }
    if (inIndex()){
      // n is every photograph that matched, across all the folders still
      // standing, so the two halves of this line answer different questions.
      var nf = refreshFolders();
      counter.textContent = nf + (nf === 1 ? ' folder' : ' folders') +
                            ' · ' + n + ' of ' + DATA.length;
    } else {
      emptyEl.style.display = 'none';
/*HIDE{*/
      if (seeHid && !seeVis && !n){
        emptyEl.textContent = 'No hidden photograph here.';
        emptyEl.style.display = 'block';
      }
/*}HIDE*/
      counter.textContent = n + ' of ' + DATA.length;
      if (folderOpen){
        var all = byGroup[openGroup].length;
/*HIDE{*/
        all = byGroup[openGroup].filter(function(j){
          return isHid(DATA[j]) ? seeHid : seeVis; }).length;
/*}HIDE*/
        crumbN.textContent = n === all
          ? n + (n === 1 ? ' photo' : ' photos') : n + ' of ' + all;
      }
    }
    // If the grid is refiltered while the overlay is open, rebuild the walk
    // list but stay on the same photograph when it survives the change.
    if (lb.classList.contains('open')) {
      var wasOn = (cur >= 0 && order.length) ? order[cur] : -1;
      order = visibleIdx();
      cur = order.indexOf(wasOn);
      if (cur < 0) {
        if (order.length) { cur = 0; show(); writeLink('photo', false); }
        else { closeLb(); writeLink(openGroup >= 0 ? 'folder' : '', false); }
      } else show();
    }
  }
  bandBtns.forEach(function(btn){
    btn.onclick = function(){
      var b = btn.dataset.band, at = bands.indexOf(b);
      // A page with two ratings switches between them, since both would be All.
      setBands(b === 'all' ? [] : bandBtns.length < 4 ? [b]
               : at >= 0 ? bands.filter(function(x){ return x !== b; }) : bands.concat(b));
      apply();
    };
  });
  var likedBtn = root.querySelector('.psc-likedonly');
  if (likedBtn) likedBtn.onclick = function(){
    likedOnly = !likedOnly;
    likedBtn.classList.toggle('on', likedOnly);
    apply();
  };

  // The filter waits for a pause in the typing. On a
  // large library each pass reads every photograph, and running one per
  // keystroke is what makes a search box feel like it is fighting back.
  var qTimer = null;
  function searchNow(value){
    clearTimeout(qTimer); qTimer = null;
    query = (value || '').toLowerCase();
    apply();
  }
  qEl.oninput = function(e){
    var raw = e.target.value;
/*TAGS{*/
    openMenu(raw);
/*}TAGS*/
    clearTimeout(qTimer);
    qTimer = setTimeout(function(){ searchNow(raw); }, 120);
  };

  // ---- sorting ------------------------------------------------------------
  // Cards are moved in the DOM rather than rebuilt, so hearts and any
  // other per-card state survive a sort. visibleIdx() walks the grid in DOM
  // order, so the lightbox arrows follow the sort with no extra bookkeeping.
  var collator = new Intl.Collator(undefined, {numeric:true, sensitivity:'base'});
  function sortCards(mode){
    var bits = mode.split('-'), key = bits[0], sign = bits[1]==='desc' ? -1 : 1;
    function value(c){
      if (key === 'hearts') return parseFloat(c.dataset.hearts || '0');
      if (key === 'score') return parseFloat(c.dataset.score || '0');
      if (key === 'date') return c.dataset.date || '';
      if (key === 'folder') return c.dataset.folder || '';
      return c.dataset.name || '';
    }
    var ordered = builtCards().sort(function(a,b){
      var va = value(a), vb = value(b), r;
      if (key === 'score' || key === 'hearts') r = va - vb;
      else if (!va && !vb) r = 0;
      // Undated or unfoldered photographs always sink to the bottom rather
      // than clumping at whichever end the direction happens to favor.
      else if (!va) return 1;
      else if (!vb) return -1;
      // Timestamps are 'YYYY-MM-DD HH:MM:SS', so a plain string comparison is
      // already chronological to the second. The collator is deliberately not
      // used here: its numeric mode reads digit runs as numbers, which is right
      // for file names and wrong for a fixed-width date.
      else if (key === 'date') r = va < vb ? -1 : va > vb ? 1 : 0;
      else r = collator.compare(va, vb);
      // Ties fall back to the rating, so equal dates stay meaningfully ordered.
      if (r === 0) return parseFloat(b.dataset.score||'0') - parseFloat(a.dataset.score||'0');
      return r * sign;
    });
    var frag = document.createDocumentFragment();
    ordered.forEach(function(c){ frag.appendChild(c); });
    grid.appendChild(frag);
  }
  var sortSel = root.querySelector('.psc-sort');
  if (sortSel) sortSel.onchange = function(e){
    // On the index the box orders the folder tiles; everywhere else it orders
    // the photographs. Each view remembers its own choice.
    if (inIndex()){ indexSort = e.target.value; sortFolders(indexSort); }
    else { photoSort = e.target.value; sortCards(photoSort); }
    apply();
  };

  // ---- folder galleries ---------------------------------------------------
  // Two ways through the same photographs: an index of folders to pick from, or
  // all of them at once. Nothing is duplicated - the cards are the same elements
  // in both, and the index hides the grid rather than emptying it, so
  // hearts, the sort order and the lightbox all survive switching back and
  // forth.
  var VIEW_KEY = 'psc-view:' + location.pathname;
  var view = root.dataset.view === 'all' ? 'all' : 'folders';
  try {
    var savedView = localStorage.getItem(VIEW_KEY);
    if (savedView === 'all' || savedView === 'folders') view = savedView;
  } catch (e) {}

  // Which photographs belong to which gallery, as indices into DATA. Indices
  // rather than elements: a folder has to be counted, covered and sorted long
  // before anybody opens it, and until they do it has no cards.
  var byGroup = GROUPS.map(function(){ return []; });
  DATA.forEach(function(p, i){ byGroup[+p.g].push(i); });

  // A-Z by name, with the same collator the Folder A-Z sort uses on cards, so
  // the two agree to the letter. Fixed rather than adjustable: a box offering
  // one order and its reverse is a control that earns nothing. Unfiled is not
  // a folder anybody named, so it sits at the end whatever it would collate as.
  var UNFILED = 'Unfiled';
  var folderOrder = GROUPS.map(function(_, i){ return i; }).sort(function(a, b){
    var na = GROUPS[a], nb = GROUPS[b];
    if ((na === UNFILED) !== (nb === UNFILED)) return na === UNFILED ? 1 : -1;
    return collator.compare(na, nb);
  });

  // '2011' for a single year, '2010-2011' for a shoot that crossed one.
  function yearSpan(a, b){
    var ya = a.slice(0, 4), yb = b.slice(0, 4);
    return ya === yb ? ya : ya + '–' + yb;
  }

  var tiles = [];
  folderOrder.forEach(function(gi){
    // A real <button>, so it is focusable, reachable by keyboard and announced
    // as a control without any of that having to be reimplemented.
    var t = document.createElement('button');
    t.type = 'button';
    t.className = 'psc-fold';
    t.dataset.group = gi;
    var mos = document.createElement('div');
    mos.className = 'psc-mosaic';
    var imgs = [];
    for (var k = 0; k < 4; k++){
      var im = document.createElement('img');
      im.loading = 'lazy'; im.alt = '';
      mos.appendChild(im); imgs.push(im);
    }
    var nm = document.createElement('div');
    nm.className = 'psc-foldname';
    nm.textContent = GROUPS[gi];
    nm.title = GROUPS[gi];
    var mt = document.createElement('div');
    mt.className = 'psc-foldmeta';
    var mc = document.createElement('span');
    var mh = document.createElement('span');
    mh.className = 'psc-fhearts';
    mt.appendChild(mc); mt.appendChild(mh);
    t.appendChild(mos); t.appendChild(nm); t.appendChild(mt);
    t.onclick = function(){ navFolder(gi); };
    folders.appendChild(t);
    tiles.push({el: t, gi: gi, mos: mos, imgs: imgs, meta: mc, hearts: mh});
  });

  // The cover shows the best of whatever currently passes the filters, so a
  // search for 'night' leaves every folder wearing its best night photograph
  // rather than a cover that no longer represents what is inside.
  function paintTile(t){
    var live = [], oldest = '', newest = '', likes = 0, ids = byGroup[t.gi];
    for (var k = 0; k < ids.length; k++){
      if (!MATCH[ids[k]]) continue;
      var p = DATA[ids[k]];
      live.push(ids[k]);
      likes += HEARTS[p.id] || 0;
      var d = p.d || '';
      if (d){ if (!oldest || d < oldest) oldest = d; if (d > newest) newest = d; }
    }
    t.el.style.display = live.length ? '' : 'none';
    if (!live.length) return;
    live.sort(function(a, b){
      return (parseFloat(DATA[b].s) || 0) - (parseFloat(DATA[a].s) || 0);
    });
    var pick = live.slice(0, 4);
    // The class drives the layout: one photograph fills the tile, two split it,
    // three put the best one down the left. Four is the plain 2x2.
    t.mos.className = 'psc-mosaic n' + pick.length;
    t.imgs.forEach(function(im, k){
      if (pick[k] === undefined){
        im.style.display = 'none'; im.removeAttribute('src'); return;
      }
      im.style.display = '';
      // Only touched when it actually changes, so typing in the search box does
      // not restart a download on every keystroke.
      var want = DATA[pick[k]].th || '';
      if (im.getAttribute('src') !== want) im.setAttribute('src', want);
    });
    t.meta.textContent = live.length + (live.length === 1 ? ' photo' : ' photos') +
      (newest ? ' · ' + yearSpan(oldest || newest, newest) : '');
    // Blank, not zero: a folder nobody has liked says nothing at all, and the
    // :empty rule then takes the element out of the layout entirely.
    t.hearts.textContent = likes > 0 ? '\u2764\ufe0f ' + likes : '';
  }

  // The heart tallies arrive after the page has drawn, and change again every
  // time somebody clicks one, so the index is repainted on both.
  function heartsChanged(){ if (inIndex()) refreshFolders(); }

  function inIndex(){ return view === 'folders' && openGroup < 0; }

  // One sort box serves both views, but they want different answers, so each
  // keeps its own choice. The index opens on A-Z because that is the order the
  // folders are meant to read in; a folder opens on the best photographs first,
  // the same as the flat gallery.
  var indexSort = 'folder-asc', photoSort = 'score-desc';

  // What a folder is worth under each ordering. Score, date and likes are read
  // off the photographs currently passing the filters, so a search reorders the
  // tiles by what actually survived it rather than by what used to be inside.
  function folderKey(gi, key){
    var best = null, likes = 0, seen = false, ids = byGroup[gi];
    for (var k = 0; k < ids.length; k++){
      if (!MATCH[ids[k]]) continue;
      var p = DATA[ids[k]];
      seen = true;
      likes += HEARTS[p.id] || 0;
      if (key === 'score'){
        var s = parseFloat(p.s) || 0;
        if (best === null || s > best) best = s;
      } else if (key === 'date'){
        var d = p.d || '';
        if (d && (best === null || d > best)) best = d;
      }
    }
    if (key === 'hearts') return seen ? likes : 0;
    return best;
  }

  // Tiles are moved rather than rebuilt, so their mosaics keep the images they
  // have already downloaded.
  function sortFolders(mode){
    var bits = mode.split('-'), key = bits[0], sign = bits[1] === 'desc' ? -1 : 1;
    // A tile has no file name of its own, so File name orders it the only way
    // that means anything here - by the folder's name.
    if (key === 'name') key = 'folder';
    var order = folderOrder.slice().sort(function(a, b){
      var na = GROUPS[a], nb = GROUPS[b];
      // Unfiled is not a folder anybody named; it sits at the end of every
      // ordering rather than leading the reversed ones.
      if ((na === UNFILED) !== (nb === UNFILED)) return na === UNFILED ? 1 : -1;
      var r;
      if (key === 'folder') r = collator.compare(na, nb);
      else {
        var va = folderKey(a, key), vb = folderKey(b, key);
        // A folder with nothing showing sinks, whichever way the sort runs.
        if (va === null && vb === null) r = 0;
        else if (va === null) return 1;
        else if (vb === null) return -1;
        else if (key === 'date') r = va < vb ? -1 : va > vb ? 1 : 0;
        else r = va - vb;
      }
      // Ties fall back to the name, so equal scores stay in a readable order.
      if (r === 0) return collator.compare(na, nb);
      return r * sign;
    });
    var pos = {};
    order.forEach(function(gi, i){ pos[gi] = i; });
    var frag = document.createDocumentFragment();
    tiles.slice().sort(function(a, b){ return pos[a.gi] - pos[b.gi]; })
         .forEach(function(t){ frag.appendChild(t.el); });
    folders.appendChild(frag);
  }

  // Called by apply() once the filters have decided what is visible.
  function refreshFolders(){
    var shown = 0;
    tiles.forEach(function(t){
      paintTile(t);
      if (t.el.style.display !== 'none') shown++;
    });
    // Score, date and likes are read off what survived the filters, so the
    // tiles are reordered alongside being repainted.
    sortFolders(indexSort);
/*HIDE{*/
    emptyEl.textContent = 'Nothing matches that search.';
/*}HIDE*/
    emptyEl.style.display = shown ? 'none' : 'block';
    return shown;
  }

  // Inside a folder, every photograph shares that folder, so ordering by it
  // sorts nothing. The options are taken out of the box there and put back in
  // All photos, where photographs really do span folders.
  //
  // Removed and reinserted rather than hidden: `hidden` on an <option> is not
  // honored everywhere, and a select that silently ignores it would show an
  // option that does nothing.
  var allSortOpts = sortSel ? [].slice.call(sortSel.options) : [];
  // Each view drops the orderings that say nothing in it.
  //
  // On the index: Score and File name. A folder is not a photograph - it has no
  // score and no file name of its own, so neither is a question anybody is
  // asking of a row of folders.
  // Inside a folder: Folder. Every photograph in there shares it.
  // In All photos: none of them - the photographs span folders, and each one
  // has a score and a name.
  function syncSortOptions(){
    if (!sortSel) return;
    var drop = inIndex() ? ['score-', 'name-']
             : (view === 'folders' && openGroup >= 0) ? ['folder-'] : [];
    var want = allSortOpts.filter(function(o){
      return !drop.some(function(d){ return o.value.indexOf(d) === 0; });
    });
    // Compared by value, not by count: the index drops two options and a folder
    // drops two different ones, so the lists are the same LENGTH in both and a
    // length check would skip the rebuild and leave the wrong two missing.
    var have = [].slice.call(sortSel.options).map(function(o){ return o.value; });
    if (have.join(',') === want.map(function(o){ return o.value; }).join(',')) return;
    sortSel.textContent = '';
    want.forEach(function(o){ sortSel.appendChild(o); });
  }

  function offers(value){
    return [].slice.call(sortSel.options).some(function(o){ return o.value === value; });
  }

  // The sort box is on screen in every view; what changes is what it offers and
  // what it acts on. Each view keeps its own choice, so moving between them
  // never silently reorders the other one.
  function syncBar(){
    syncSortOptions();
    if (sortSel){
      var want = inIndex() ? indexSort : photoSort;
      // A choice the box no longer carries falls back to the order that view
      // opens on - which differs, since the index cannot offer Score and a
      // folder cannot offer Folder.
      if (!offers(want)){
        if (inIndex()) { indexSort = 'folder-asc'; want = indexSort; }
        else { photoSort = 'score-desc'; want = photoSort; sortCards(want); }
      }
      sortSel.value = want;
      if (inIndex()) sortFolders(indexSort);
    }
    root.classList.toggle('psc-view-folders', view === 'folders');
    root.classList.toggle('psc-open', view === 'folders' && openGroup >= 0);
    root.querySelectorAll('.psc-views button').forEach(function(b){
      b.classList.toggle('on', b.dataset.view === view);
    });
    // The 'on' class is what a sighted visitor sees; aria-pressed is the same
    // fact for everybody else.
    root.querySelectorAll('.psc-views button,.psc-bar button[data-band],'
                          + '.psc-likedonly').forEach(function(b){
      b.setAttribute('aria-pressed', b.classList.contains('on') ? 'true' : 'false');
    });
  }

  // Both entering and leaving a folder put you at the top of the gallery.
  // Landing halfway down a folder you have never seen, at whatever offset the
  // index happened to be scrolled to, is disorienting.
  function toTop(){
    if (root.getBoundingClientRect().top < 0) root.scrollIntoView({block: 'start'});
  }

  function openFolder(gi){
    openGroup = gi;
    crumb.querySelector('h3').textContent = GROUPS[gi];
    // This is where a folder's photographs come into the page.
    ensureView();
    syncBar(); apply(); toTop();
    // The tile that was activated has just been hidden, which would drop the
    // keyboard back to the top of the document. The way out of the folder is
    // where someone arriving here needs to be.
    focusSoon(crumb.querySelector('.psc-back'));
  }

  function closeFolder(){
    var was = openGroup;
    openGroup = -1;
    syncBar(); apply(); toTop();
    // Back to the tile just left, not to the top of the index.
    focusSoon(root.querySelector('.psc-fold[data-group="' + was + '"]'));
  }

  // Focus after the browser has finished laying the new state out; setting it
  // on an element that is still display:none does nothing at all.
  function focusSoon(el){
    if (!el) return;
    requestAnimationFrame(function(){
      if (el.isConnected && el.offsetParent !== null) el.focus();
    });
  }

  function setView(v){
    view = v;
    openGroup = -1;
    try { localStorage.setItem(VIEW_KEY, v); } catch (e) {}
    // All photos is an explicit ask for everything at once, so it is the one
    // view that does build the whole grid.
    ensureView();
    syncBar(); apply();
  }

  root.querySelectorAll('.psc-views button').forEach(function(b){
    b.onclick = function(){ setView(b.dataset.view); writeLink('', false); };
  });
  var backBtn = root.querySelector('.psc-back');
  if (backBtn) backBtn.onclick = navCloseFolder;
  ensureView();
  syncBar();

  // ---- thumbnail size -----------------------------------------------------
  // Pinching a phone zooms the page, which magnifies one column rather than
  // showing more; these reflow the grid instead. The chosen step is remembered
  // per page, so a visitor who prefers a dense contact sheet keeps it.
  (function zoom(){
    var STEPS = [100, 115, 130, 160, 200, 240, 300, 380, 480, 620];
    var smaller = root.querySelector('.psc-smaller'),
        bigger  = root.querySelector('.psc-bigger');
    if (!smaller || !bigger) return;
    var KEY = 'psc-colw:' + location.pathname;
    var base = parseInt(getComputedStyle(root).getPropertyValue('--psc-colw'), 10) || 260;
    // Start from the step nearest the width the page was published with, so
    // --column-width still sets the default a first-time visitor sees.
    // A narrow screen starts two-up: one column at the published width fills a
    // phone, which is not a contact sheet. Any saved choice still wins.
    var want = innerWidth < 600 ? 160 : base;
    var at = 0;
    STEPS.forEach(function(w, i){
      if (Math.abs(w - want) < Math.abs(STEPS[at] - want)) at = i;
    });
    try {
      var saved = STEPS.indexOf(parseInt(localStorage.getItem(KEY), 10));
      if (saved >= 0) at = saved;
    } catch (e) {}

    function apply(){
      root.style.setProperty('--psc-colw', STEPS[at] + 'px');
      smaller.disabled = at === 0;
      bigger.disabled = at === STEPS.length - 1;
      try { localStorage.setItem(KEY, STEPS[at]); } catch (e) {}
    }
    smaller.addEventListener('click', function(){ if (at > 0) { at--; apply(); } });
    bigger.addEventListener('click', function(){
      if (at < STEPS.length - 1) { at++; apply(); } });
    apply();
  })();

  // ---- hearts -------------------------------------------------------------
  // Everything below is wrapped so that any failure - service down, network
  // blocked, adblocker, CDN in the way - leaves the gallery completely
  // functional with the hearts simply absent.
  (function hearts(){
    if (!HEARTS_API) return;

    // One identifier per browser, minted once. It is not an account and
    // identifies nobody: the service stores only a salted hash of it.
    var TOKEN_KEY = 'psc-heart-token';
    var token = '';
    try {
      token = localStorage.getItem(TOKEN_KEY) || '';
      if (!token) {
        token = (crypto && crypto.randomUUID) ? crypto.randomUUID()
              : 'x' + Math.random().toString(36).slice(2) +
                      Math.random().toString(36).slice(2);
        localStorage.setItem(TOKEN_KEY, token);
      }
    } catch (e) {
      // Private browsing with storage blocked. Hearts still work for this
      // page view; they just will not be remembered on the next one.
      token = 'x' + Math.random().toString(36).slice(2) +
                    Math.random().toString(36).slice(2);
    }

    function api(path, opts){
      opts = opts || {};
      opts.headers = opts.headers || {};
      opts.headers['X-Heart-Token'] = token;
      opts.cache = 'no-store';
      return fetch(HEARTS_API + path, opts).then(function(r){
        if (!r.ok) throw new Error('HTTP ' + r.status);
        return r.json();
      });
    }

    // The tally for each photograph, so the card and the overlay always agree
    // no matter which one was clicked.
    var TALLY = {};

    function paintRow(row, count, mine){
      var btn = row.querySelector('.psc-heart');
      var num = row.querySelector('.psc-hcount');
      btn.classList.toggle('on', !!mine);
      btn.setAttribute('aria-pressed', mine ? 'true' : 'false');
      btn.title = mine ? 'Remove your like' : 'Like this photograph';
      num.textContent = count > 0 ? count : '';
      row.dataset.count = count;
      // Mirrored onto the card so sortCards can read it alongside date, name
      // and rating without knowing anything about hearts.
      var card = row.closest('.psc-card');
      if (card) card.dataset.hearts = count;
      row.dataset.mine = mine ? '1' : '';
    }

    // The tally is recorded whether or not anything is showing it. HEARTS is
    // what the folder index and the Liked filter read, and a folder nobody has
    // opened has no cards to read instead.
    function record(id, count, mine){
      TALLY[id] = {count: count, mine: !!mine};
      HEARTS[id] = count;
    }

    // Paint every row showing this photograph - its card, and the overlay if it
    // happens to be open on it.
    function paintPhoto(id, count, mine){
      record(id, count, mine);
      var sel = '.psc-heart[data-photo-id="' + id + '"]';
      [root, lb].forEach(function(scope){
        var btn = scope.querySelector(sel);
        if (btn) paintRow(btn.closest('.psc-hearts'), count, mine);
      });
      heartsChanged();
    }

    // Bring a set of heart rows up to date with the tallies already in hand,
    // and reveal them. Used once when the service answers, and again for every
    // card built after that.
    function paintRows(rows){
      rows.forEach(function(row){
        var btn = row.querySelector('.psc-heart');
        if (!btn) return;
        var t = TALLY[btn.dataset.photoId];
        if (!t) return;
        paintRow(row, t.count, t.mine);
        row.classList.remove('psc-pending');   // reveal only on success
      });
    }

    // Called by show() as the overlay moves between photographs.
    paintLbHeart = function(id){
      if (!lbHearts) return;
      var t = TALLY[id];
      lbHearts.querySelector('.psc-heart').dataset.photoId = id;
      lbHearts.classList.toggle('psc-pending', !t);
      if (t) paintRow(lbHearts, t.count, t.mine);
    };

    var answered = false;
    // Cards built after the service has answered - when a folder is opened -
    // arrive with their heart rows still hidden, so they are caught up here.
    paintNewCardHearts = function(made){
      if (!answered) return;
      var rows = [];
      made.forEach(function(c){
        var r = c.querySelector('.psc-hearts');
        if (r) rows.push(r);
      });
      paintRows(rows);
    };

    api('', {method: 'GET'}).then(function(data){
      var counts = data.counts || {}, mine = {};
      (data.mine || []).forEach(function(id){ mine[id] = true; });
      // Every photograph, not just the ones with a card: the folder index is
      // drawn from these numbers and most of its folders are still unopened.
      DATA.forEach(function(p){ record(p.id, counts[p.id] || 0, !!mine[p.id]); });
      answered = true;
      paintRows([].slice.call(root.querySelectorAll('.psc-hearts')));
      if (lbOpenOn()) paintLbHeart(lbOpenOn());
      heartsChanged();          // the folder index shows each folder's total
      // The tallies arrive after the grid is built, so a visitor who is already
      // on "Most liked" would be looking at an order built from zeroes.
      // Deliberately NOT re-sorted when someone clicks a heart: photographs
      // rearranging under the cursor is disorienting.
      var sel = root.querySelector('.psc-sort');
      if (sel && sel.value.indexOf('hearts') === 0) sortCards(sel.value);
      // Only offer the Liked filter once real counts exist. Pressing it while
      // every card still reads zero would empty the grid.
      if (likedBtn) likedBtn.classList.remove('psc-pending');
    }).catch(function(){
      // Leave every row hidden. Nothing is logged to the console: a visitor
      // does not need to see that a feature they never knew about is down.
    });

    // Both scopes: the overlay is re-parented to <body> and no longer bubbles
    // up to the gallery root.
    [root, lb].forEach(function(scope){
    scope.addEventListener('click', function(ev){
      var btn = ev.target.closest && ev.target.closest('.psc-heart');
      if (!btn) return;
      ev.stopPropagation();          // in the overlay, the backdrop closes
      var row = btn.closest('.psc-hearts');
      if (!row || row.classList.contains('psc-pending')) return;

      // Optimistic: the button responds instantly, and is put back if the
      // request fails. On this host the round trip is a few milliseconds, so a
      // spinner would flicker rather than inform.
      var id = btn.dataset.photoId;
      var was = TALLY[id] || {count: parseInt(row.dataset.count || '0', 10),
                              mine: !!row.dataset.mine};
      var nowMine = !was.mine;
      paintPhoto(id, Math.max(0, was.count + (nowMine ? 1 : -1)), nowMine);
      btn.disabled = true;

      api('/' + id, {method: nowMine ? 'POST' : 'DELETE'})
        .then(function(res){
          // Trust the server's number over the optimistic one: another
          // visitor may have hearted the same photograph in between.
          paintPhoto(id, res.count, res.hearted);
        })
        .catch(function(){
          paintPhoto(id, was.count, was.mine);
          toast('Could not save that like - the service may be down');
        })
        .then(function(){ btn.disabled = false; });
    });
    });
  })();

  // Which element actually scrolls varies by theme: sometimes <html>,
  // sometimes <body>. Locking only one of them leaves the page scrolling
  // behind the overlay, so lock both and restore exactly what was there.
  var navPrev = lb.querySelector('.psc-prev'),
      navNext = lb.querySelector('.psc-next'),
      lbCount = lb.querySelector('.psc-count-lb'),
      lbCap   = lb.querySelector('.psc-cap'),
      lbDims  = lb.querySelector('.psc-dims-lb');

  // The arrows walk whatever is VISIBLE, so they follow the All / Top picks /
  // Strong buttons and the search box with no extra bookkeeping. The list is
  // captured on open and rebuilt if the grid is refiltered underneath.
  var order = [], cur = -1;
  function visibleIdx(){
    // Read the live grid so the walk order matches what the visitor sees,
    // including after a sort has moved the cards around.
    var out = [], live = grid.children;
    for (var i = 0; i < live.length; i++)
      if (!live[i].classList.contains('psc-hidden')) out.push(+live[i].dataset.idx);
    return out;
  }
  function show(){
    if (cur < 0 || !order.length) return;
    var p = DATA[order[cur]];
    lbImg.src = p.pv || p.th || '';
    lbImg.alt = p.n || '';
    lbCap.textContent = p.n || '';
    // Kept out of the caption: a long file name would push it past the
    // ellipsis, and this is the view where resolution actually matters.
    lbDims.textContent = p.r || '';
    if (paintLbHeart) paintLbHeart(p.id);
    lbCount.textContent = (cur + 1) + ' / ' + order.length;
    var many = order.length > 1;
    navPrev.style.display = many ? 'flex' : 'none';
    navNext.style.display = many ? 'flex' : 'none';
    [-1, 1].forEach(function(d){          // warm the neighbors
      var n = DATA[order[(cur + d + order.length) % order.length]];
      if (n) { var im = new Image(); im.src = n.pv || n.th || ''; }
    });
  }
  function step(d){
    if (!order.length) return;
    cur = (cur + d + order.length) % order.length;    // wraps at both ends
    show();
    // A photograph stepped to by hand gets its full turn, not the remainder of
    // the one before it.
    if (playing()) armSlide();
    // Replaced rather than pushed: fifty photographs swiped through should not
    // take fifty presses of Back to leave.
    writeLink('photo', false);
  }

  // ---- slideshow ----------------------------------------------------------
  // The overlay already walks a list of photographs; a slideshow is that list
  // on a timer, so this adds a clock and gets out of the way rather than
  // building a second viewer.
  // A quick run through a shortlist, comfortable viewing, and two for leaving
  // it running on a screen. The speed button steps through them in order.
  var SLIDE_PRESETS = [4000, 8000, 15000, 30000];
  var SLIDE_MS = 8000;               // the default, until a visitor picks another
  var IDLE_MS = 2500;                // stillness before the controls fade
  var SPEED_KEY = 'psc-slide-ms';
  // A visitor's own choice of speed is remembered in their browser. Only a
  // value that is still one of the presets is honored, so changing the list
  // later cannot strand anybody on a speed the button can no longer reach.
  try {
    var savedMs = parseInt(localStorage.getItem(SPEED_KEY), 10);
    if (SLIDE_PRESETS.indexOf(savedMs) >= 0) SLIDE_MS = savedMs;
  } catch (e) {}
  var playBtn = lb.querySelector('.psc-play');
  var speedBtn = lb.querySelector('.psc-speed');
  var slideTimer = null, idleTimer = null, wakeLock = null;
  // The outgoing frame, held on top while the new one loads underneath.
  var fadeImg = document.createElement('img');
  fadeImg.className = 'psc-fade'; fadeImg.alt = '';
  lb.appendChild(fadeImg);
  var calm = window.matchMedia && matchMedia('(prefers-reduced-motion:reduce)');

  function playing(){ return !!slideTimer; }

  // Cross-fade, unless the system has been asked for less motion, in which
  // case the swap is a plain cut.
  function crossFade(advance){
    if ((calm && calm.matches) || !lbImg.src) { advance(); return; }
    fadeImg.src = lbImg.src;
    fadeImg.style.transition = 'none';
    fadeImg.style.opacity = '1';
    advance();
    requestAnimationFrame(function(){
      requestAnimationFrame(function(){
        fadeImg.style.transition = '';
        fadeImg.style.opacity = '0';
      });
    });
  }

  // Every tick re-arms its own successor rather than repeating on an interval,
  // so a slow photograph cannot stack ticks up behind it.
  function armSlide(){
    clearTimeout(slideTimer);
    // step() re-arms the clock itself, so a photograph reached by hand and one
    // reached by the timer are treated the same.
    slideTimer = setTimeout(function(){ crossFade(function(){ step(1); }); }, SLIDE_MS);
  }

  function wake(){
    lb.classList.remove('psc-idle');
    clearTimeout(idleTimer);
    if (playing()) idleTimer = setTimeout(function(){
      lb.classList.add('psc-idle');
    }, IDLE_MS);
  }

  // The screen going to sleep halfway through is the one failure a slideshow
  // cannot recover from. Unsupported everywhere it is unsupported, silently.
  function holdScreen(on){
    try {
      if (on && navigator.wakeLock && !wakeLock)
        navigator.wakeLock.request('screen').then(function(l){ wakeLock = l; },
                                                  function(){});
      else if (!on && wakeLock) { wakeLock.release(); wakeLock = null; }
    } catch (e) {}
  }

  function syncPlay(){
    if (!playBtn) return;
    var on = playing();
    playBtn.innerHTML = on ? '&#10074;&#10074;' : '&#9654;';
    playBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
    playBtn.setAttribute('aria-label', on ? 'Pause slideshow' : 'Play slideshow');
    playBtn.title = (on ? 'Pause slideshow' : 'Play slideshow') + ' (P)';
  }

  function startSlide(){
    if (playing() || order.length < 2) return;
    armSlide(); holdScreen(true); syncPlay(); wake();
  }
  function stopSlide(){
    clearTimeout(slideTimer); slideTimer = null;
    clearTimeout(idleTimer); idleTimer = null;
    lb.classList.remove('psc-idle');
    holdScreen(false); syncPlay();
  }
  function toggleSlide(){ playing() ? stopSlide() : startSlide(); }

  if (playBtn) playBtn.addEventListener('click', function(e){
    e.stopPropagation(); toggleSlide();
  });

  function seconds(ms){ return Math.round(ms / 100) / 10; }
  function syncSpeed(){
    if (!speedBtn) return;
    var s = seconds(SLIDE_MS);
    speedBtn.textContent = s + 's';
    speedBtn.setAttribute('aria-label', 'Slideshow speed: ' + s +
                          (s === 1 ? ' second' : ' seconds') + ' per photo');
  }
  // The next preset along, wrapping back to the fastest. Mid-slideshow the
  // photograph on screen starts its new, full interval from now.
  if (speedBtn) speedBtn.addEventListener('click', function(e){
    e.stopPropagation();                   // the backdrop would close the overlay
    var at = SLIDE_PRESETS.indexOf(SLIDE_MS);
    SLIDE_MS = SLIDE_PRESETS[(at + 1) % SLIDE_PRESETS.length];
    try { localStorage.setItem(SPEED_KEY, String(SLIDE_MS)); } catch (e2) {}
    syncSpeed();
    if (playing()) armSlide();
  });
  syncSpeed();

  // Anything at all from the visitor brings the controls back; while playing,
  // it also restarts the countdown to their leaving again.
  // Pointer events cover touch as well, so there is no separate touch listener.
  ['pointermove', 'keydown', 'focusin']
    .forEach(function(ev){ lb.addEventListener(ev, wake, {passive: true}); });
  // Whether the controls were still hidden when the press landed. This matters
  // on a touchscreen and only there: a mouse wakes them on the way to the
  // click, so by then a click on the backdrop means what it always meant. A
  // finger has no way to hover first, so its first tap has to be the one that
  // brings the controls back rather than closing the overlay.
  var pressedHidden = false;
  lb.addEventListener('pointerdown', function(){
    pressedHidden = playing() && lb.classList.contains('psc-idle');
    wake();
  }, {passive: true});

  // A slideshow left in a background tab would run through the whole folder
  // unseen, so it holds its place instead.
  document.addEventListener('visibilitychange', function(){
    if (!lb.classList.contains('open') || !playing()) return;
    if (document.hidden) clearTimeout(slideTimer);
    else { armSlide(); holdScreen(true); }
  });

  var lockPrev = null;
  // Pinning the body at its current offset stops the page moving behind the
  // overlay. Two details matter on iOS, and both are about ROTATION:
  //
  //  * no overflow:hidden on <html>. That freezes the layout viewport at the
  //    portrait width; Safari then finds a 390px page in an 844px window after
  //    a rotation and scales up from the top-left to fill it. The fixed body
  //    alone already leaves nothing to scroll.
  //  * left/right rather than width. The body has to be free to stretch to the
  //    new width, and a fixed width is the same freeze by another route.
  function setScrollLock(on){
    var bd = document.body;
    if (on) {
      if (lockPrev) return;
      var y = window.scrollY || document.documentElement.scrollTop || 0;
      lockPrev = {y: y, position: bd.style.position, top: bd.style.top,
                  left: bd.style.left, right: bd.style.right};
      bd.style.position = 'fixed';
      bd.style.top = (-y) + 'px';
      bd.style.left = '0';
      bd.style.right = '0';
    } else if (lockPrev) {
      bd.style.position = lockPrev.position;
      bd.style.top = lockPrev.top;
      bd.style.left = lockPrev.left;
      bd.style.right = lockPrev.right;
      window.scrollTo(0, lockPrev.y);
      lockPrev = null;
    }
  }

  // iOS Safari sometimes rescales the whole page when the device is rotated,
  // anchored at the top-left. It shows up most on a short page - one of the
  // filter buttons pressed, so there are only a couple of rows - and it is not
  // confined to the lightbox, so this watches the gallery as a whole.
  //
  // Briefly pinning maximum-scale forces Safari back to 1; the tag is restored
  // a moment later so pinch-to-zoom keeps working everywhere on the site.
  function unzoom(){
    var meta = document.querySelector('meta[name="viewport"]');
    if (!meta) return;
    var was = meta.getAttribute('content');
    if (/maximum-scale/.test(was)) return;      // the site already pins it
    meta.setAttribute('content', was + ',maximum-scale=1');
    setTimeout(function(){ meta.setAttribute('content', was); }, 350);
  }

  // Only a rotation that ZOOMED counts. Somebody who pinched in deliberately
  // and then turned the phone keeps their zoom: the correction fires when the
  // scale was 1 before the turn and is not 1 after it.
  (function watchRotation(){
    var vv = window.visualViewport;
    if (!vv) return;
    var wasScale = vv.scale, wasPortrait = vv.height >= vv.width;
    vv.addEventListener('resize', function(){
      var nowPortrait = vv.height >= vv.width;
      var turned = nowPortrait !== wasPortrait;
      if (turned && wasScale <= 1.01 && vv.scale > 1.01) unzoom();
      // Read after the correction is queued: the next resize compares against
      // where this one left off.
      wasPortrait = nowPortrait;
      wasScale = vv.scale;
    });
  })();
  var lbReturn = null;                 // where the keyboard came from
  function openLb(i){
    order = visibleIdx();
    cur = order.indexOf(i);
    if (cur < 0) { order = [i]; cur = 0; }   // opened something already filtered out
    lbReturn = document.activeElement;
    lb.classList.add('open');
    show();
    setScrollLock(true);
    focusSoon(lb.querySelector('.x'));
  }
  function closeLb(){
    // Leave the page on the photograph being looked at, not the one that was
    // clicked several swipes ago.
    var card = cur >= 0 && order.length
      ? grid.querySelector('.psc-card[data-idx="' + order[cur] + '"]') : null;
    stopSlide();
    lb.classList.remove('open');
    lbImg.src=''; fadeImg.src = ''; fadeImg.style.opacity = '0';
    setScrollLock(false);
    if (card && !card.classList.contains('psc-hidden'))
      card.scrollIntoView({block: 'center'});
    // Back where it came from, or to this photograph's own card when the
    // overlay was opened from a link and there is nowhere to go back to.
    var back = (lbReturn && lbReturn.isConnected && lbReturn.offsetParent !== null)
      ? lbReturn : (card && card.querySelector('.psc-shot'));
    lbReturn = null;
    focusSoon(back);
  }

  // Tab stays inside the overlay while it is open. Without this the keyboard
  // walks off into the page behind, which is still there and still scrolled.
  lb.addEventListener('keydown', function(e){
    if (e.key !== 'Tab' || !lb.classList.contains('open')) return;
    var stops = [].slice.call(lb.querySelectorAll('button,[href],[tabindex]:not([tabindex="-1"])'))
                  .filter(function(el){ return el.offsetParent !== null; });
    if (!stops.length) return;
    var first = stops[0], last = stops[stops.length - 1];
    if (e.shiftKey && document.activeElement === first){ e.preventDefault(); last.focus(); }
    else if (!e.shiftKey && document.activeElement === last){ e.preventDefault(); first.focus(); }
  });

  // Swipe between photographs. A drag is a swipe only when it is decisively
  // sideways: a mostly-vertical one is someone trying to dismiss or scroll,
  // and a short one is a tap that wandered.
  var tx = 0, ty = 0, tracking = false;
  lb.addEventListener('touchstart', function(e){
    if (e.touches.length !== 1) { tracking = false; return; }
    tracking = true; tx = e.touches[0].clientX; ty = e.touches[0].clientY;
  }, {passive: true});
  lb.addEventListener('touchend', function(e){
    if (!tracking || order.length < 2) return;
    tracking = false;
    var t = e.changedTouches[0];
    var dx = t.clientX - tx, dy = t.clientY - ty;
    if (Math.abs(dx) < 45 || Math.abs(dx) < Math.abs(dy) * 1.5) return;
    step(dx < 0 ? 1 : -1);
  }, {passive: true});
  // Backdrop closes; the photo and the arrows must not.
  lb.addEventListener('click', function(e){
    if (e.target !== lb) return;
    // Mid-slideshow, with the controls faded out, a click on the backdrop is
    // far more likely to mean "show me the buttons" than "close this".
    if (pressedHidden) { pressedHidden = false; return; }
    navCloseLb();
  });
  lbImg.addEventListener('click', function(e){ e.stopPropagation(); });
  navPrev.addEventListener('click', function(e){ e.stopPropagation(); step(-1); });
  navNext.addEventListener('click', function(e){ e.stopPropagation(); step(1); });
  lb.querySelector('.x').addEventListener('click', function(e){
    e.stopPropagation(); navCloseLb(); });
  // overflow:hidden on html/body is not reliably honored for wheel scrolling,
  // so the gesture is canceled at source while the overlay is open. Needs
  // passive:false or preventDefault is ignored.
  function blockScroll(e){ if (lb.classList.contains('open')) e.preventDefault(); }
  lb.addEventListener('wheel', blockScroll, {passive: false});
  // A two-finger sideways flick on a trackpad arrives as wheel events carrying
  // deltaX. Momentum fires dozens of them, so the accumulator locks after one
  // step and only rearms once the flick has died down.
  var wacc = 0, wlock = false, wtimer = null;
  lb.addEventListener('wheel', function(e){
    if (!lb.classList.contains('open') || order.length < 2) return;
    if (Math.abs(e.deltaX) <= Math.abs(e.deltaY)) return;   // vertical: not ours
    clearTimeout(wtimer);
    wtimer = setTimeout(function(){ wacc = 0; wlock = false; }, 240);
    if (wlock) return;
    wacc += e.deltaX;
    if (Math.abs(wacc) < 60) return;
    var dir = wacc < 0 ? -1 : 1;
    wacc = 0; wlock = true;
    step(dir);
  }, {passive: true});
  lb.addEventListener('touchmove', blockScroll, {passive: false});
  document.addEventListener('keydown', function(e){
    if (!lb.classList.contains('open')) return;
    if (e.key === 'Escape') navCloseLb();
    else if (e.key === 'ArrowLeft')  { e.preventDefault(); step(-1); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); step(1); }
    else if (e.key === 'p' || e.key === 'P') { e.preventDefault(); toggleSlide(); }
    else if (e.key === 'Home') { e.preventDefault(); cur = 0; show(); writeLink('photo', false); }
    else if (e.key === 'End')  { e.preventDefault(); cur = order.length - 1; show();
                                 writeLink('photo', false); }
  });

  // ---- links to a folder or a photograph ----------------------------------
  // The address carries what is open:
  //
  //   ?folder=arches-national-park    that folder
  //   ?photo=3f9c1d84b0e77265         that photograph, inside its folder
  //
  // Ghost ignores both, so nothing on the server has to know these exist.
  // Opening a folder or a photograph adds a history entry, so a phone's Back button closes the
  // overlay or returns to the index instead of leaving the page; stepping
  // through the overlay only rewrites the entry it is on.
  //
  // The value is whatever somebody typed or was sent. It is only
  // ever looked up, never written into the page, and the tables it is looked
  // up in have no prototype - on an ordinary object, '?folder=constructor'
  // would find something.
  function slugify(name){
    var s = String(name);
    if (s.normalize) s = s.normalize('NFKD').replace(/[̀-ͯ]/g, '');
    s = s.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '');
    // A name with no Latin letters at all still needs a link.
    return s || encodeURIComponent(String(name).toLowerCase());
  }
  // The key a link is matched on. Encoding is normalized, so a link survives a
  // browser or a chat app re-encoding it on the way.
  function linkKey(raw){
    try { return encodeURIComponent(decodeURIComponent(raw)).toLowerCase(); }
    catch (e) { return ''; }
  }
  var SLUGS = [], SLUG_TO_G = Object.create(null), ID_TO_I = Object.create(null);
  GROUPS.forEach(function(name, gi){
    // Two folders can come down to the same words once punctuation goes;
    // the second gets a number rather than stealing the first one's link.
    var s = slugify(name), base = s, n = 2;
    while (linkKey(s) in SLUG_TO_G) s = base + '-' + (n++);
    SLUGS.push(s); SLUG_TO_G[linkKey(s)] = gi;
  });
  DATA.forEach(function(p, i){ ID_TO_I[String(p.id).toLowerCase()] = i; });

  // What is open, as a pair, or null on the index.
  function currentTarget(){
    if (lb.classList.contains('open') && cur >= 0 && order.length)
      return ['photo', DATA[order[cur]].id];
    if (view === 'folders' && openGroup >= 0) return ['folder', SLUGS[openGroup]];
    return null;
  }
  // The address for what is open now. A query string rather than a '#',
  // because a '#' never leaves the browser: a link preview is built by a
  // machine fetching the address, and it only ever sees this part. Any other
  // query the page arrived with - a Ghost referral tag, say - is kept.
  function linkUrl(target){
    var u = location.href.split('#')[0].split('?');
    var keep = (u[1] || '').split('&').filter(function(kv){
      return kv && kv.indexOf('photo=') !== 0 && kv.indexOf('folder=') !== 0;
    });
    if (target) keep.push(target[0] + '=' + encodeURIComponent(target[1]));
    return u[0] + (keep.length ? '?' + keep.join('&') : '');
  }
  // The browser's own title follows what is open, so a tab, a bookmark and a
  // history entry all name the thing being looked at rather than the page it
  // sits on - and say the same as the card a shared link draws.
  var BASE_TITLE = document.title;
  function syncTitle(){
    var t = currentTarget();
    if (!t) document.title = BASE_TITLE;
    else if (t[0] === 'photo')
      document.title = (DATA[order[cur]] && DATA[order[cur]].n) || BASE_TITLE;
    else document.title = GROUPS[openGroup] || BASE_TITLE;
  }

  // push: a new history entry. Otherwise the current one is rewritten, and
  // keeps knowing whether this page pushed it - which is what decides whether
  // closing something can safely go Back, or would leave the site.
  function writeLink(kind, push){
    try {
      var st = history.state, url = linkUrl(currentTarget());
      if (push) history.pushState({psc: kind, pushed: true}, '', url);
      else history.replaceState({psc: kind, pushed: !!(st && st.pushed && st.psc === kind)},
                                '', url);
    } catch (e) {}
    syncTitle();
  }
  function pushedHere(kind){
    var st = history.state;
    return !!(st && st.psc === kind && st.pushed);
  }

  function navFolder(gi){ openFolder(gi); writeLink('folder', true); }
  // The folder name on a card: that folder, and everything in it, so whatever
  // was narrowing the page is cleared. Already inside it - a card from a merged
  // subfolder - there is no new place to add to the history.
  function navWholeFolder(gi){
    clearTimeout(qTimer); qTimer = null;
    qEl.value = ''; query = '';
/*TAGS{*/
    selected.length = 0; closeMenu(); renderChips();
/*}TAGS*/
    setBands([]); likedOnly = false;
    if (likedBtn) likedBtn.classList.remove('on');
    var there = view === 'folders' && openGroup === gi;
    view = 'folders';
    openFolder(gi); writeLink('folder', !there);
  }
  function navPhoto(i){ openLb(i); writeLink('photo', true); }
  // Closing goes Back when this page put the entry there, so Back and the
  // close button agree. Otherwise - a photograph opened straight from a link -
  // Back would leave the gallery, so the entry is rewritten instead.
  function navCloseLb(){
    if (pushedHere('photo')) { history.back(); return; }
    closeLb(); writeLink(openGroup >= 0 ? 'folder' : '', false);
  }
  function navCloseFolder(){
    if (pushedHere('folder')) { history.back(); return; }
    closeFolder(); writeLink('', false);
  }

  // What the address asks for, or null.
  function readTarget(){
    var q = (location.search || '').replace(/^\?/, '').split('&');
    for (var i = 0; i < q.length; i++){
      var m = /^(folder|photo)=(.+)$/.exec(q[i]);
      if (m) return {kind: m[1], key: linkKey(m[2])};
    }
    return null;
  }
  function notHere(kind){
    toast(kind === 'photo' ? 'That photograph is no longer in this gallery'
                           : 'That folder is no longer in this gallery');
    try { history.replaceState(null, '', linkUrl(currentTarget())); } catch (e) {}
  }
  // first: the page has just loaded from a link. Otherwise Back or Forward
  // has moved between entries this page made.
  function openFromLink(first){
    var t = readTarget(), lbOpen = lb.classList.contains('open');
    if (!t){
      // Nothing to do on arrival; going back to it means leaving our states.
      if (first) return;
      if (lbOpen) closeLb();
      if (view === 'folders' && openGroup >= 0) closeFolder();
      return;
    }
    if (t.kind === 'folder'){
      if (!(t.key in SLUG_TO_G)) return notHere('folder');
      var gi = SLUG_TO_G[t.key];
      if (lbOpen) closeLb();
      // A link wins over the view this visitor last chose, without replacing
      // it: the saved choice is still there the next time they come in.
      view = 'folders';
      if (openGroup !== gi) openFolder(gi); else { syncBar(); apply(); }
      return;
    }
    if (!(t.key in ID_TO_I)) return notHere('photo');
    var i = ID_TO_I[t.key];
    // Opened inside its own folder, so the arrows walk the shoot it came from.
    // In All photos, Back and Forward stay in All photos.
    if (first || view === 'folders'){
      view = 'folders';
      if (openGroup !== DATA[i].g) openFolder(DATA[i].g);
    }
    if (lbOpen){
      order = visibleIdx(); cur = order.indexOf(i);
      if (cur < 0) { order = [i]; cur = 0; }
      show();
    } else openLb(i);
  }
  // followLink returns from several places; the title follows all of them.
  function followLink(first){ openFromLink(first); syncTitle(); }
  window.addEventListener('popstate', function(){ followLink(false); });

  // ---- copy or share a link -----------------------------------------------
  // On a phone the system share sheet, which is what a person on a phone
  // expects; on a computer the clipboard, which is what they expect there.
  var canShare = !!(navigator.share && window.matchMedia &&
                    matchMedia('(pointer:coarse)').matches);
  function shareLink(url, title){
    if (canShare){ navigator.share({title: title, url: url}).catch(function(){}); return; }
    function done(){ toast('Link copied'); }
    function fallback(){
      var ta = document.createElement('textarea');
      ta.value = url; ta.setAttribute('readonly', '');
      ta.style.cssText = 'position:fixed;top:-1000px;opacity:0';
      document.body.appendChild(ta); ta.select();
      var ok = false;
      try { ok = document.execCommand('copy'); } catch (e) {}
      ta.remove();
      if (ok) done(); else toast('Copy this link: ' + url);
    }
    if (navigator.clipboard && navigator.clipboard.writeText)
      navigator.clipboard.writeText(url).then(done, fallback);
    else fallback();
  }
  var lbLink = lb.querySelector('.psc-link-lb');
  var crumbLink = root.querySelector('.psc-crumb .psc-link');
  // On a phone the overlay is the photograph, so 'Share' needs no object and
  // the button stays narrow. The header is a row of controls, where it does.
  if (canShare){
    if (lbLink) lbLink.textContent = 'Share';
    if (crumbLink) crumbLink.textContent = 'Share gallery';
  }
  if (lbLink) lbLink.addEventListener('click', function(e){
    e.stopPropagation();                   // the backdrop closes the overlay
    if (cur < 0 || !order.length) return;
    var p = DATA[order[cur]];
    shareLink(linkUrl(['photo', p.id]), p.n || document.title);
  });
  if (crumbLink) crumbLink.addEventListener('click', function(){
    if (openGroup < 0) return;
    shareLink(linkUrl(['folder', SLUGS[openGroup]]), GROUPS[openGroup]);
  });

  apply();
  followLink(true);
  if (passFailed)
    toast('Some photographs could not be loaded. Reload the page to try again.');
  }
})();
</script>
"""


# Grouping lives in photo_scout so the published page and the local report
# cannot drift apart on what counts as one folder.
folder_group = ps.folder_group


def page_code(source: str, no_tags: bool, show_hidden: bool = False) -> str:
    """
    The page's CSS or script, without the parts it was not asked for: what is
    between the TAGS markers for --no-tags, and between the HIDE markers without
    --show-hidden. A page carries no code for what it does not do.
    """
    for name, keep in (("TAGS", not no_tags), ("HIDE", show_hidden)):
        if not keep:
            source = re.sub(rf"/\*{name}\{{\*/.*?/\*\}}{name}\*/\n?", "", source, flags=re.S)
        source = re.sub(rf"/\*(?:{name}\{{|\}}{name})\*/\n?", "", source)
    return source


def build_gallery_html(items: list[dict],
                       local: bool = False, bleed: bool = True,
                       max_width: int = 1800, col_width: int = 260,
                       gap: int = 8, title_size: str = "compact",
                       hearts_url: str = "", view: str = "folders",
                       folder_outline: str = DEFAULT_FOLDER_OUTLINE,
                       gate_url: str = "", gallery_slug: str = "",
                       no_tags: bool = False, show_hidden: bool = False,
                       all_photos: bool = False, name: str = "", was: tuple = ()) -> str:
    """
    One self-contained HTML card.

    The photographs are emitted as a single JSON payload rather than a few
    hundred blocks of markup: the page stays small, the Ghost editor does not
    have to hold an enormous string, and rendering happens once in the browser.

    Note what is absent - there are no file:// links. Those are meaningless to a
    visitor and would publish your directory layout.

    show_hidden adds the hide boxes, the Visible and Hidden buttons, and a button that
    saves the choices along with the tags. all_photos adds the Maybe and Low buttons.

    gallery_slug names the gallery's bucket folder. name is what a visitor's tags are
    kept under, the same whatever the page's slug; was lists the slugs it had before,
    to find tags saved by address.
    """
    # Narrowed to the two words it can be before it reaches an attribute. The
    # command line already constrains it; this is for any other caller, so the
    # attribute cannot be anything but one of these whatever is passed in.
    view = "all" if view == "all" else "folders"
    # Gallery names are sent once in their own list and referred to by number.
    # Spelled out on every photograph they would be the single largest thing in
    # the payload - a few hundred repetitions of the same long folder name - and
    # the whole gallery has to fit inside one Lexical document.
    #
    # Sorted here only so the published markup is stable between runs. The page
    # decides display order for itself, with the same collator it uses for every
    # other sort, so 'Folder A-Z' and the default agree to the letter.
    groups = sorted({folder_group(it["folder"]) for it in items},
                    key=lambda s: (s.casefold(), s))
    group_index = {name: i for i, name in enumerate(groups)}

    payload = []
    for it in items:
        note_main, note_flag = ps.split_note(it["note"])
        entry = {
            "id": it["photo_id"],
            "v": it["verdict"],
            "s": it["score"],
            "n": it["filename"],
            # A date baked into the folder name is dropped from the display -
            # the capture date beside it already says when. The name as it
            # stands on disk is kept in "fr" so a search for it still works.
            "f": ps.strip_folder_date(it["folder"]),
            # Which gallery this belongs to, as an index into the list above.
            "g": group_index[folder_group(it["folder"])],
            # 'YYYY-MM-DD HH:MM:SS' (or just the date when the camera recorded
            # no clock time). One field: it sorts as plain text down to the
            # minute, and the browser renders the long form, so the payload does
            # not carry the same moment twice.
            "d": it.get("taken_at") or "",
            # '6000 x 4000 - 24.0 MP'. Pre-rendered here rather than sent as two
            # numbers: the browser would only ever format it this one way.
            "r": it.get("resolution") or "",
            # The facts, and separately any named fault, which the page
            # colors so it can be scanned rather than read.
            "note": note_main,
            **({"w": note_flag} if note_flag else {}),
            # local=True renders straight from the files beside this page, so a
            # dry run shows the real gallery rather than a grid of broken images.
            "th": (it.get("thumb_rel") or it.get("preview_rel")) if local
                  else (it.get("thumb_url") or it.get("preview_url")),
            "pv": (it.get("preview_rel") or it.get("thumb_rel")) if local
                  else (it.get("preview_url") or it.get("thumb_url")),
        }
        if show_hidden and it.get("hidden"):
            entry["h"] = 1
        if it["folder"] and it["folder"] != entry["f"]:
            entry["fr"] = it["folder"]
        payload.append(entry)

    data_json = ps.script_json({"g": groups, "p": payload}, ensure_ascii=False)

    pal = ps.folder_palette(folder_outline)
    css = (page_code(GALLERY_CSS, no_tags, show_hidden).replace("__MAXW__", str(max_width))
                      .replace("__COLW__", str(col_width))
                      .replace("__GAPPX__", f"{gap}px")
                      .replace("__FOLDLINE__", pal["line"])
                      .replace("__FOLDLINEHOVER__", pal["hover"])
                      .replace("__HEADCSS__", TITLE_SIZE_CSS[title_size]))
    # No endpoint means no heart buttons at all, rather than dead ones.
    hearts_attr = (f' data-hearts="{html.escape(hearts_url, quote=True)}"'
                   if hearts_url else "")
    # Photographs served by the image Worker (--s3-upload). The page asks it
    # for a pass before loading any, and the Worker recognizes the gallery by
    # the marker: Ghost leaves the whole card out for a visitor who may not see
    # the page, so the marker is there exactly when the photographs may be.
    if gate_url and gallery_slug:
        hearts_attr += (f' data-pass="{html.escape(gate_url, quote=True)}"'
                        f' data-psc-gallery="{html.escape(gallery_slug, quote=True)}"')
    if name:
        hearts_attr += f' data-psc-name="{html.escape(name, quote=True)}"'
    if was:
        hearts_attr += f' data-psc-was="{html.escape(" ".join(was), quote=True)}"'
    # Which view the page opens on. The visitor's own last choice, kept in their
    # browser, wins over this - but only for a page they have already opened.
    view_class = " psc-view-folders" if view == "folders" else ""
    return (
        f'<div class="psc-wrap{" psc-bleed" if bleed else ""}{view_class}"'
        f' data-view="{view}"{hearts_attr} role="region" aria-label="Photo gallery">'
        + css +
        '<div class="psc-bar">'
        # Folders first and leftmost: it is the way in, and on a phone the bar
        # wraps, so the control that changes the most has to be the one that
        # stays on the first line.
        '<span class="psc-views">'
        '<button class="psc-vfolders" data-view="folders" type="button" '
        'title="Browse by folder">Folders</button>'
        '<button class="psc-vall" data-view="all" type="button" '
        'title="Every photograph on one page">All photos</button>'
        '</span>'
        + ('<span class="psc-shows" role="group" aria-label="Photographs shown" '
           'style="display:none">'
           '<button class="psc-showvis" type="button">Visible</button>'
           '<button class="psc-showhid" type="button">Hidden</button></span>'
           if show_hidden else '') +
        '<button data-band="all" class="on" type="button">All</button>'
        '<button data-band="TOP PICK" type="button">Top picks</button>'
        '<button data-band="STRONG" type="button">Strong</button>'
        + ('<button data-band="MAYBE" type="button">Maybe</button>'
           '<button data-band="LOW" type="button">Low</button>' if all_photos else '')
        + ('<button class="psc-likedonly psc-pending" type="button" '
           'title="Show only photographs someone has liked">Liked</button>'
           if hearts_url else '') +
        '<span class="psc-searchwrap">'
        + ('' if no_tags else '<span class="psc-chips"></span>') +
        '<input class="psc-q" type="search" aria-label="Search photographs" '
        'placeholder="search name, folder, date'
        + (' or rating">' if no_tags else
           ', rating or tag"><span class="psc-tagmenu"></span>') +
        '</span>'
        '<select class="psc-sort" title="Sort order" aria-label="Sort order">'
        # Score first, so it is what the page opens on. The heart options sit
        # under it rather than above: with them first, a gallery published with
        # a heart service would have defaulted to Most liked.
        '<option value="score-desc">Score, highest first</option>'
        '<option value="score-asc">Score, lowest first</option>'
        + (('<option value="hearts-desc">Most liked</option>'
            '<option value="hearts-asc">Least liked</option>') if hearts_url else '') +
        '<option value="date-desc">Date, newest first</option>'
        '<option value="date-asc">Date, oldest first</option>'
        '<option value="folder-asc">Folder A-Z</option>'
        '<option value="folder-desc">Folder Z-A</option>'
        '<option value="name-asc">File name A-Z</option>'
        '<option value="name-desc">File name Z-A</option>'
        '</select>'
        + ('' if no_tags else
           ('' if show_hidden else '<button class="psc-save" type="button" '
            'title="Download your tags as a file">Save tags</button>') +
           '<button class="psc-load" type="button" '
           'title="Load tags from a file you saved">Load tags</button>') +
        ('<button class="psc-savehid" type="button" title="Download your choices as a '
           'file for Photo Scout">Save ' + ('' if no_tags else 'tags &amp; ') + 'hidden</button>'
           if show_hidden else '') +
        '<span class="psc-zoom">'
        '<button class="psc-smaller" type="button" aria-label="Smaller thumbnails" '
        'title="Smaller thumbnails, more per row">&minus;</button>'
        '<button class="psc-bigger" type="button" aria-label="Larger thumbnails" '
        'title="Larger thumbnails, fewer per row">+</button>'
        '</span>'
        f'<span class="psc-count" role="status" aria-live="polite">'
        f'{len(items)} of {len(items)}</span>'
        '</div>'
        '<div class="psc-toast" role="status" aria-live="polite"></div>'
        '<div class="psc-crumb">'
        '<button class="psc-back" type="button">&#8249; All folders</button>'
        '<h3></h3><span class="psc-crumbn"></span>'
        '<button class="psc-link" type="button" '
        'title="Copy a link that opens this folder">Copy link to gallery</button>'
        '</div>'
        '<div class="psc-folders"></div>'
        '<div class="psc-empty">Nothing matches that search.</div>'
        '<div class="psc-grid"></div>'
        '<div class="psc-lb" role="dialog" aria-modal="true" tabindex="-1" '
        'aria-label="Photograph">'
        '<button class="x" type="button" aria-label="Close">&times;</button>'
        '<button class="psc-nav psc-prev" type="button" aria-label="Previous">&#8249;</button>'
        '<button class="psc-nav psc-next" type="button" aria-label="Next">&#8250;</button>'
        '<span class="psc-cap"></span><span class="psc-dims-lb"></span>'
        + ('<div class="psc-hearts psc-hearts-lb psc-pending">'
           '<button class="psc-heart" type="button" aria-pressed="false" '
           'aria-label="Like this photograph">'
           '\u2764\ufe0f</button><span class="psc-hcount"></span></div>'
           if hearts_url else '') +
        '<span class="psc-lbfoot">'
        '<button class="psc-play" type="button" aria-pressed="false" '
        'aria-label="Play slideshow" title="Play slideshow (P)">&#9654;</button>'
        '<button class="psc-speed" type="button" '
        'aria-label="Slideshow speed: 8 seconds per photo" '
        'title="Seconds per photo - press to change">8s</button>'
        '<span class="psc-count-lb"></span>'
        '</span>'
        '<button class="psc-link-lb" type="button" '
        'title="Copy a link that opens this photograph">Copy link to photo</button>'
        '<img alt=""></div>'
        '<div class="psc-foot">Generated by '
        # noopener, deliberately without noreferrer: the latter would strip the
        # Referer header and the project would never see where its visitors came
        # from. noopener is the half that matters for security.
        f'<a href="{html.escape(ps.PROJECT_URL, quote=True)}" target="_blank" '
        'rel="noopener">Photo Scout</a> &middot; scores are model '
        'estimates, not verdicts &mdash; trust your eye.&trade;</div>'
        f'<script type="application/json" class="psc-data">{data_json}</script>'
        + page_code(GALLERY_JS, no_tags, show_hidden) +
        '</div>'
    )


def resolve_title(title: str, title_size: Optional[str]) -> tuple[str, str, str]:
    """
    Work out (title to store in Ghost, heading treatment, what to tell the user).

    A blank --title means "no heading on the page". Ghost still needs a name to
    file the page under, so UNTITLED_GHOST_TITLE stands in and the heading is
    hidden instead. Passing --title-size explicitly overrides that, which is the
    way to see the stand-in if you ever want it.
    """
    title = (title or "").strip()
    if title:
        return title, (title_size or "compact"), ""
    return UNTITLED_GHOST_TITLE, (title_size or "hide"), (
        f"No --title given, so the page heading is hidden. Ghost will list this "
        f"page as '{UNTITLED_GHOST_TITLE}'.")


def lexical_with_html_card(inner_html: str) -> str:
    """
    Wrap the gallery in a Lexical document containing a single HTML card.

    Ghost 6's Admin API accepts Lexical only, so raw HTML is delivered as an
    'html' card node rather than as a post body.
    """
    doc = {
        "root": {
            "children": [
                {"type": "html", "version": 1, "html": inner_html}
            ],
            "direction": None, "format": "", "indent": 0,
            "type": "root", "version": 1,
        }
    }
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

class Plan(NamedTuple):
    """What is about to be published, for the summary shown before it is."""
    total: int
    counts: str                     # "142 top picks, 423 strong"
    alerts: tuple                   # (line, further lines) for each thing to look at
    notes: tuple                    # what those mean, in a sentence or two
    ask: bool                       # one of them takes a yes
    hints: tuple                    # what to do instead, said after a no


def plan_for(args, items: list[dict], held: int, back: list[dict]) -> Plan:
    """held is how many hidden photographs there are; back, those that no longer are."""
    total = len(items)
    counts = [(sum(1 for i in items if i["verdict"] == v), name)
              for v, name in (("TOP PICK", "top picks"), ("STRONG", "strong"),
                              ("MAYBE", "maybe"), ("LOW", "low"))]
    text = ", ".join(f"{n:,} {name}" for n, name in counts[:4 if args.all_photos else 2])
    extra = sum(n for n, _ in counts[2:])
    hidden = held if args.show_hidden else 0
    alerts, notes, hints = [], [], []
    if extra:
        alerts.append((f"Includes {extra:,} rated MAYBE or LOW (--all-photos)", ()))
    if hidden:
        alerts.append((f"Includes {hidden:,} hidden photo{'' if hidden == 1 else 's'} (--show-hidden)", ()))
    elif held:
        text += f" ({held:,} hidden, left out)"
    flags = " and ".join(["--all-photos"] * bool(extra) + ["--show-hidden"] * bool(hidden))
    if flags:
        notes.append("Anyone who can open the page sees these photos"
                     + (", their ratings and notes." if extra else "."))
        if args.s3_upload:
            # soft refuses to remove more than half of a gallery's files.
            force = (extra + hidden) * 2 > total
            notes.append(f"Taking them off the page later leaves their images in the bucket. To delete "
                         f"those too, publish without {flags} and add --s3-delete "
                         + ("force (can't be undone)." if force else "soft."))
        else:
            notes.append("Taking them off the page later leaves their images in Ghost, open to anyone "
                         f"with their link. To remove those too, publish without {flags}, then run "
                         "--ghost-cleanup list.")
        hints.append(f"Leave out {flags} to publish without them.")
    if back:
        # It may be on purpose, or a tags.json that took the place of a better
        # one; only the person publishing knows which.
        names = [i["rel_path"] for i in back[:10]]
        if len(back) > 10:
            names.append(f"and {len(back) - 10} more")
        alerts.append((f"{len(back):,} photo(s) you had hidden will show: {ps.TAGS_FILE} or the "
                       "near-duplicates changed", tuple(names)))
        hints.append(f"To hide them again, tick hide in the report, save the tags and replace {ps.TAGS_FILE}.")
    return Plan(total, text, tuple(alerts), tuple(notes), bool(flags or back), tuple(hints))


OPEN_TO = {"public": "open to everyone", **{k: v for k, v in ACCESS_LABELS.items() if k != "public"}}


def state(n: Optional[int], status: str, access: str) -> str:
    """'2,822 photos, published, members only'."""
    parts = [f"{n:,} photo{'' if n == 1 else 's'}"] if n is not None else []
    if status == "draft":
        parts.append("draft (only for people signed in to Ghost admin, or with its preview link)")
    else:
        parts += [shown(status or "unknown", 20), OPEN_TO.get(access, "limited access")]
    return ", ".join(parts)


def tell(text: str, mark: str = "-", steps=()) -> None:
    """One thing to know once the page is up: '!' for what needs doing, '-' for the rest."""
    lines = textwrap.wrap(text, 82, break_on_hyphens=False, break_long_words=False)
    for n, line in enumerate(lines):
        show(f"    {mark if not n else ' '} {line}", "alert" if mark == "!" else "")
    for n, step in enumerate(steps, 1):
        show(f"        {n}. {step}")


def page_now(page: dict) -> list[str]:
    changed = gal.nice_date(page.get("updated_at"), clock=True)
    return [state(gal.photo_count(gal.card(page)), page.get("status"), page.get("visibility") or "public"),
            *([f"Last changed {changed}"] if changed else [])]


def upload_lines(sizes: Optional[tuple], where: str) -> list[str]:
    """What will be sent, and where; nothing if it could not be worked out."""
    if not sizes:
        return []
    send, size, there = sizes
    if not send:
        return [f"nothing new: all {there:,} images are already in {where}"]
    import photo_scout_s3 as s3
    return [f"{send:,} image{'' if send == 1 else 's'}, about {s3.human_bytes(size)}, to {where}",
            *([f"{there:,} already there {'is' if there == 1 else 'are'} used again"] if there else [])]


def show_plan(title: str, url: str, now: list, new: list, alerts, notes, upload=()) -> None:
    """What is there, what will be, and anything to look at first."""
    show()
    show(f"  {title}   {url}", "bold")
    show()
    for head, lines in (("Now", now), ("New", new), ("Upload", upload)):
        for i, line in enumerate(lines):
            show(f"    {head if not i else '':<10}{line}")
    if alerts:
        show()
    for line, more in alerts:
        for n, part in enumerate(textwrap.wrap(line, 82, break_on_hyphens=False, break_long_words=False)):
            show(f"    {' ' if n else '!'} {part}", "alert")
        for m in more:
            show(f"        {m}")
    if notes:
        show()
    for note in notes:
        for line in textwrap.wrap(note, 84, break_on_hyphens=False, break_long_words=False):
            show(f"    {line}")
    show()


def after_show_hidden(n: int, out_dir: Path, on_s3: bool, no_tags: bool) -> None:
    """How to take it all off again, said when such a page has just gone up."""
    what = (f"{n:,} hidden photo{' is' if n == 1 else 's are'} on this page" if n else
            "This page has the hide boxes on it") + ". When you have finished:"
    steps = [f"If you changed anything there, press Save {'' if no_tags else 'tags & '}hidden, and "
             f"put the file in\n           {out_dir}",
             "Publish again without --show-hidden"
             + (". Add --s3-delete soft to delete their images too" if on_s3 else "")]
    if not on_s3:
        steps.append("Run --ghost-cleanup list, to clear their images out of a self-hosted Ghost")
    tell(what, "!" if n else "-", steps)


class Spot(NamedTuple):
    """Where a gallery is going: the page it replaces, if any, and its bucket folder."""
    page: Optional[dict]
    folder: str
    name: str = ""                  # what visitors' tags are kept under
    was: tuple = ()                 # slugs the page had before
    moved: tuple = ()               # (record, page) to put right once this is published


# Publishing takes a yes. The test suites that are not about that turn it off.
ASK_TO_PUBLISH = True


def refuse(page: dict) -> None:
    ps.log(f"ERROR: /{page['slug']}/ is a page Photo Scout did not make "
           f"({shown(page.get('title') or 'no title', 80)}).")
    ps.log("       It is never replaced, not even with --yes. Choose another --slug.")


def ask_which(slug: str, page: dict, args) -> str:
    """'update' the gallery renamed to page, make a 'new' one, or '' to stop."""
    if not interactive():
        ps.log("Stopped. Nothing was published, because --yes can't say which you want:")
        ps.log(f"  --slug {page['slug']} updates that gallery")
        ps.log(f"  --slug {slug} --new-gallery makes a new, separate one")
        return ""
    show(f"  1. Update it at /{page['slug']}/")
    # A new page does not take on the renamed one's access.
    show(f"  2. Make a new, separate gallery at /{slug}/ "
         f"({'draft' if args.status == 'draft' else OPEN_TO[args.access or 'public']})")
    show("  3. Stop")
    try:
        answer = input("  Which? [1/2/3, Enter to stop] ").strip()
    except EOFError:
        answer = ""
    if answer not in ("1", "2"):
        ps.log("Stopped. Nothing was published.")
        return ""
    return {"1": "update", "2": "new"}[answer]


def find_spot(client, manifest: Manifest, args, site: str, place: str, plan: Plan,
              upload, unseen: str = "that needs the key") -> Optional[Spot]:
    """
    Look at what is at --slug before anything is uploaded, show what publishing
    will do, and ask, once, if anything about it takes a yes.

    place is the bucket destination up to the gallery's own folder, '' when the
    images go to Ghost. upload(folder) gives the lines about what will be sent.
    None means stop. args.slug follows a renamed gallery.
    Without a client, which a dry run may not have, it only shows the plan.
    """
    def url(slug):
        return f"{args.site.rstrip('/')}/{slug}/"

    if client is None:
        show_plan("DRY RUN", url(args.slug), [f"not checked: {unseen}"],
                  [state(plan.total, args.status, args.access or "public"), plan.counts],
                  plan.alerts, plan.notes, upload(args.slug))
        return Spot(None, args.slug)
    ps.log(f"Checking {url(args.slug)}")
    records, search = manifest.galleries, gal.Search(client)
    found = gal.locate(client, records, search, site, args.slug, bool(place))
    page, record, moved, beside = found.page, found.record, (), False
    alerts, notes, hints = list(plan.alerts), list(plan.notes), list(plan.hints)
    ask = plan.ask or ASK_TO_PUBLISH
    title, question, now = "NEW GALLERY", "Publish this gallery?", ["nothing at this address"]

    if found.kind == "here":
        if not gal.card(page):
            if not args.dry_run:
                refuse(page)
                return None
            alerts.append((f"Photo Scout did not make the page there ({shown(page.get('title') or 'no title', 80)}), "
                           "so publishing would stop", ()))
        elif args.new_gallery and not args.dry_run:
            ps.log(f"ERROR: --new-gallery, but /{args.slug}/ already exists. Choose another --slug.")
            return None
    elif found.kind == "unclear":
        names = ", ".join(f"/{s}/" for s in found.others)
        if not args.new_gallery and not args.dry_run:
            ps.log(f"Stopped. No page is at /{args.slug}/ now, but more than one names its bucket "
                   f"folder: {names}.")
            ps.log("Nothing was published. Use --slug with one of those to update it, or")
            ps.log(f"--slug {args.slug} --new-gallery to make a new, separate gallery.")
            return None
        alerts.append((f"More than one page names this gallery's bucket folder: {names}", ()))
        record = None
    elif found.kind == "renamed" and args.new_gallery:
        now.append(f"The gallery that was here is now at /{page['slug']}/, and is not changed")
        moved = ((record, page),) if record else ()
        page, record, beside = None, None, True
    elif found.kind == "deleted":
        if record:
            title, question = "DELETED GALLERY", "Publish it again?"
            now = ["no page here: it was deleted from Ghost"
                   + (f", last published {gal.nice_date(record['published_at'])}"
                      if record["published_at"] else "")]
            alerts.append(("This gallery was deleted. Publishing makes a new page at the same address", ()))
        elif place and place + args.slug in records.uploads():
            last = records.uploads()[place + args.slug][1]
            now.append(f"Images were uploaded for it {gal.nice_date(last)}, so its page may have been deleted")
        access = record["access"] if record else "public"
        if access != "public" and not args.access:
            alerts.append((f"It was {ACCESS_LABELS.get(access, 'limited')}. The new page is open to everyone "
                           f"once published. Add --access {access} to keep it as it was", ()))

    renamed = found.kind == "renamed" and page is not None
    access = args.access or (page.get("visibility") if page else "") or "public"
    if page:
        title, now = "UPDATE GALLERY", page_now(page)
        question = "Update this gallery?"
        hints.append("To make another gallery instead, use a different --slug.")
        was_access, live = page.get("visibility") or "public", page.get("status") == "published"
        if renamed:
            title = "RENAMED GALLERY"
            now.append(f"Was at /{args.slug}/ when last published here")
        elif record and record["slug"] != page["slug"]:
            now.append(f"Was at /{record['slug']}/ when last published here, and renamed in Ghost")
        elif not record and gal.card(page):
            title, question = "REPLACE GALLERY", "Replace this gallery?"
            alerts.append(("This computer has no record of publishing it. Its content will be replaced", ()))
        if live and args.status == "draft":
            alerts.append(("Goes OFFLINE: it becomes a draft. Add --status published to keep it up", ()))
        elif not live and args.status == "published":
            alerts.append(("Goes LIVE: it is a draft now", ()))
        if args.access and access != was_access:
            alerts.append((f"Access changes: {OPEN_TO.get(was_access, 'limited access')} -> {OPEN_TO[access]}", ()))
    if access != "public" and (not page or args.access and access != (page.get("visibility") or "public")):
        notes.append("Members sign in through Ghost. For a private gallery, sign-up has to be "
                     "invite-only (Settings -> Membership).")
    if not page and not args.dry_run:
        try:
            if client.post_at(args.slug):
                alerts.append((f"A post also has the address /{args.slug}/, and visitors may see it instead. "
                               "A different --slug avoids that", ()))
        except (GhostError, OSError):
            ps.log("NOTE: could not check whether a post has the same address.")

    def folder_for(page, record):
        return (gal.pick_folder(client, records, search, site, page["slug"] if page else args.slug,
                                page, record, place) if place else args.slug)

    folder = folder_for(page, record)
    show_plan("DRY RUN" if args.dry_run else title, url(page["slug"] if page else args.slug), now,
              [state(plan.total, args.status, access), plan.counts], alerts, notes, upload(folder))
    if args.dry_run:
        if page and gal.card(page):
            show("  Publishing would ask " + ("whether to update this gallery or make a new one."
                                               if renamed else "before updating it."))
    elif renamed:
        choice = ask_which(args.slug, page, args)
        if not choice:
            return None
        moved = ((record, page),) if record else ()
        if choice == "new":
            page, record, beside = None, None, True
            folder = folder_for(None, None)
            if place:
                ps.log(f"Bucket folder: {folder}")
    elif ask and not confirm(f"  {question}", args.yes):
        ps.log("Stopped. Nothing was published or changed.")
        for hint in hints:
            ps.log(hint)
        return None
    if page:
        args.slug = page["slug"]

    was = gal.earlier_slugs(gal.card(page)) if page else []
    if page:
        mine = records.by_page(site, page.get("id")) or record
        was += [*mine["was"].split(), mine["slug"]] if mine else []
        named = gal.label(gal.card(page))
        # Named after the slug it was first published under, unless that was taken.
        was += [named] if named and not mine else []
    was = tuple(w for w in dict.fromkeys(was) if w != args.slug)
    name = gal.pick_name(records, site, args.slug, page, record, folder if place else "", beside)
    return Spot(page, folder, name, was, moved)


def may_replace(page: dict, args, what: str) -> bool:
    """Asked again, about a page that is not as it was when the summary was shown."""
    if not gal.card(page):
        refuse(page)
        return False
    if not ASK_TO_PUBLISH:
        return True
    show_plan("CHECK AGAIN", f"{args.site.rstrip('/')}/{page['slug']}/", page_now(page), [],
              [(f"This page was {what} while the images were uploading", ())], [])
    if confirm("  Update it anyway?", args.yes):
        return True
    ps.log("Stopped. The page was not changed. Images already uploaded are used again next time.")
    return False


def still_clear(client, spot: Spot, args) -> tuple[bool, Optional[dict]]:
    """
    Look again just before saving, since the uploads can take an hour. Returns
    whether to go on, and the page to replace.
    """
    now = client.find_page(args.slug)
    if spot.page and (not now or now.get("id") != spot.page.get("id")):
        ps.log(f"Stopped. The page at /{args.slug}/ was renamed, deleted or replaced while the images "
               "were uploading.")
        ps.log("The gallery was not published. Run this again: images already uploaded are used again.")
        return False, None
    if now and not spot.page:
        return may_replace(now, args, "created"), now
    if now and now.get("updated_at") != spot.page.get("updated_at"):
        return may_replace(now, args, "changed"), now
    return True, now


def note_left_behind(client, manifest: Manifest, store, site: str, place: str, page_id: str) -> None:
    """After a publish: galleries gone from Ghost whose images are still in the bucket."""
    try:
        gone = gal.left_behind(client, manifest.galleries, store, site, place, page_id, ps.log)
    except Exception as exc:        # the gallery is up; this is only a courtesy
        tell(f"Could not check for deleted galleries: {str(exc).splitlines()[0][:160]}")
        return
    if gone:
        import photo_scout_s3 as s3
        each = ", ".join(f"{name} ({n:,} files, {s3.human_bytes(size)})" for name, n, size in gone)
        tell(f"{len(gone)} deleted galler{'y still has' if len(gone) == 1 else 'ies still have'} "
             f"files in your bucket: {each}. Run --list-galleries for details")


def shared_with(client, folder: str, page_id: str) -> Optional[list[str]]:
    """Other pages and posts that show images from this bucket folder, or None if unknown."""
    try:
        return [f"/{i.page['slug']}/" for i in gal.Search(client).using(folder)
                if i.page["id"] != page_id]
    except (GhostError, OSError) as exc:
        ps.log(f"       {str(exc).splitlines()[0]}")
        return None


def reading_client(args, admin_key: str) -> Optional[GhostClient]:
    """Ghost, for a run that only reads the site, or None, having said what is wrong."""
    try:
        ghost_jwt(admin_key)
    except ValueError as exc:
        ps.log(f"ERROR: {exc}")
        ps.log("       Wanted: the ADMIN API key, shaped '<24-hex id>:<64-hex secret>'.")
        return None
    admin_url = (args.admin_url or args.site).rstrip("/")
    if plaintext_endpoint(admin_url) and not args.insecure_http:
        ps.log(f"ERROR: {admin_url} is plain http, and would carry the Admin API key "
               "in the clear.")
        ps.log("       Use https, or --insecure-http if the network is yours.")
        return None
    return GhostClient(admin_url, admin_key, user_agent=args.user_agent)


def list_galleries(args, s3_dest) -> int:
    """--list-galleries: from the records alone, or checked against Ghost and the bucket."""
    path = Path(args.manifest).expanduser().resolve() if args.manifest else HERE / PUBLISH_DB
    if not path.exists() and not args.site and not s3_dest:
        ps.log(f"No galleries found: nothing has been published from here ({path}).")
        return 0
    client = store = None
    place = ""
    if args.site:
        admin_key = args.key or os.environ.get("GHOST_ADMIN_KEY")
        if not admin_key:
            ps.log("NOTE: no Admin API key (--key or GHOST_ADMIN_KEY), so pages are not checked.")
        else:
            client = reading_client(args, admin_key)
            if not client:
                return 2
    if s3_dest:
        import photo_scout_s3 as s3
        try:
            store = s3.S3Store(*s3_dest, profile=args.s3_profile, endpoint=args.s3_endpoint,
                               provider=args.s3_provider)
        except s3.S3Error as exc:
            ps.log(f"ERROR: {exc}")
            return 2
        ps.log(f"Looking in {store.describe}")
        place = s3.destination_id(store.endpoint, *s3_dest, "")
    manifest = Manifest(path)
    try:
        return gal.run_list(manifest.galleries, ps.log,
                            gal.site_key(args.site) if args.site else None,
                            gal.Search(client) if client else None, store, place,
                            (lambda q: confirm(q, args.yes)) if args.yes or interactive() else None)
    except (GhostError, gal.s3.S3Error) as exc:
        ps.log(f"ERROR: {exc}")
        return 1
    finally:
        manifest.conn.close()


def register_hearts(args, items: list[dict]) -> bool:
    """
    Tell the heart service which photographs exist, and say whether it took them.

    Without this the service rejects every heart, because it will not accept an
    identifier it has never been told about. Failure here is reported but never
    fatal: a gallery that publishes with hearts temporarily unavailable is far
    better than one that does not publish.
    """
    token = args.hearts_token or os.environ.get("HEARTS_ADMIN_TOKEN")
    base = args.hearts_url
    if base.startswith("/"):
        base = args.site.rstrip("/") + base
    url = base.rstrip("/") + "/_photos"
    body = json.dumps({"photos": [{"photo_id": it["photo_id"],
                                   "rel_path": it["rel_path"]} for it in items]}
                      ).encode()
    req = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "X-Admin-Token": token,
        "User-Agent": args.user_agent,
    })
    try:
        with open_signed(req, timeout=30) as resp:  # nosec B310
            out = json.loads(resp.read().decode())
        ps.log(f"Hearts: {out.get('registered', 0):,} photographs registered")
        return True
    except urllib.error.HTTPError as exc:
        detail = exc.read()[:200].decode(errors="replace")
        ps.log(f"WARNING: could not update the heart allowlist "
               f"({exc.code}) {detail}")
        if exc.code == 401:
            ps.log("         The admin token was rejected. Check "
                   "HEARTS_ADMIN_TOKEN matches the one the service was started with.")
    except Exception as exc:
        ps.log(f"WARNING: could not reach the heart service at {url}: {exc}")
        if not args.hearts_register_only:
            ps.log("         The gallery will publish; hearts will be absent until "
                   "the service is reachable.")
    return False


def run_ghost_cleanup(args) -> int:
    """--ghost-cleanup list or forget; photo_scout_ghost_cleanup.py does the work."""
    import photo_scout_ghost_cleanup as gc
    out_dir = Path(args.out).expanduser().resolve() if args.out else ps.DEFAULT_OUT_DIR
    manifest_path = Path(args.manifest).expanduser().resolve() if args.manifest \
        else HERE / PUBLISH_DB
    if args.ghost_cleanup == "forget":
        return gc.run_forget(args.site, manifest_path, args.user_agent, ps.log)

    admin_key = args.key or os.environ.get("GHOST_ADMIN_KEY")
    if not admin_key:
        ps.log("ERROR: --ghost-cleanup list needs the Admin API key (--key or "
               "GHOST_ADMIN_KEY), to read the site's posts and pages.")
        return 2
    client = reading_client(args, admin_key)
    if not client:
        return 2
    try:
        return gc.run_list(client, args.site.rstrip("/"), manifest_path, out_dir, ps.log)
    except GhostError as exc:
        ps.log(f"ERROR: {exc}")
        return 1


def main(argv=None) -> int:
    opened: list[Manifest] = []
    try:
        return run(argv, opened)
    finally:
        # Python may otherwise leave the file open for a while, and Windows will
        # not move or delete an open file.
        for manifest in opened:
            manifest.conn.close()


def run(argv, opened: list[Manifest]) -> int:
    """What main() does. opened collects the records it opens, for main() to close."""
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--site",
                    help="Required. Public site URL, e.g. https://example.com. Used for the "
                         "final link; image paths are stored site-relative.")
    ap.add_argument("--admin-url", metavar="URL",
                    help="Admin API base if it differs from --site, e.g. "
                         "https://admin.example.com. Shown in Ghost as the API URL "
                         "on the integration page. Defaults to --site.")
    ap.add_argument("--key", metavar="ID:SECRET",
                    help="Ghost Admin API key, 89 characters shaped "
                         "'<24-hex id>:<64-hex secret>', from Ghost admin -> "
                         "Settings -> Advanced -> Integrations. NOT the Content "
                         "API key. Set GHOST_ADMIN_KEY instead to keep it out of "
                         "your shell history. Not needed for --dry-run.")
    ap.add_argument("--out", help="photo_scout output directory "
                                  "(default: _photo_scout beside this script)")
    ap.add_argument("--slug", default=DEFAULT_SLUG, help=f"Page slug (default {DEFAULT_SLUG})")
    ap.add_argument("--title", default=DEFAULT_TITLE,
                    help="Heading shown above the gallery. Blank by default, "
                         "which also collapses the theme's heading band so the "
                         "photographs start at the top of the page.")
    ap.add_argument("--description", default=DEFAULT_DESCRIPTION, metavar="TEXT",
                    help="What a link to the gallery says underneath its title "
                         "when it is shared, and what search engines show. Pass "
                         "an empty string to leave whatever Ghost already has.")
    ap.add_argument("--status", choices=("draft", "published"), default="draft",
                    help="Publish state of the Ghost page (default draft, so you "
                         "can look before it goes live)")
    ap.add_argument("--manifest", metavar="FILE",
                    help="Upload manifest location (default: publish.sqlite3 beside "
                         "this script). Must NOT live inside the photo_scout output "
                         "directory, which --reset deletes.")
    ap.add_argument("--width", choices=("full", "content"), default="full",
                    help="'full' breaks the grid out of the theme's narrow content "
                         "column and scales it to the browser window (default). "
                         "'content' leaves it inside the column.")
    ap.add_argument("--max-width", type=int, default=1800, metavar="PX",
                    help="Cap on the grid's width in full mode (default 1800)")
    ap.add_argument("--column-width", type=int, default=260, metavar="PX",
                    help="Minimum width of a grid column; smaller means more "
                         "columns (default 260)")
    ap.add_argument("--gap", type=int, default=8, metavar="PX",
                    help="Space above and below the gallery within the host page "
                         "(default 8). Themes often add a large margin here; this "
                         "replaces it. Negative values are allowed, and tuck the "
                         "gallery up closer to the page title.")
    ap.add_argument("--title-size", choices=("compact", "keep", "hide"),
                    default=None,
                    help="What to do with the host page's own title block. "
                         "compact trims the theme's oversized heading band down "
                         "to something the gallery sits under; keep leaves the "
                         "theme alone; hide removes it entirely. Defaults to "
                         "hide when --title is blank, compact otherwise.")
    ap.add_argument("--user-agent", metavar="STRING", default=USER_AGENT,
                    help="Override the User-Agent sent to Ghost. Only needed if a "
                         "CDN in front of your site is fussy about it.")
    ap.add_argument("--hearts-url", metavar="PATH", default="",
                    help="Where the heart service lives, e.g. /api/hearts. "
                         "Same-origin path is strongly preferred - no CORS, no "
                         "second certificate. Omit it and no heart buttons are "
                         "rendered at all.")
    ap.add_argument("--hearts-register-only", action="store_true",
                    help="Register the heart allowlist and stop. Nothing is "
                         "uploaded and the Ghost page is not touched. Use this "
                         "when the buttons are there but clicking one says "
                         "'unknown photo_id'.")
    ap.add_argument("--hearts-token", metavar="TOKEN",
                    help="Admin token for the heart service, so this script can "
                         "register which photographs may be hearted. Or set "
                         "HEARTS_ADMIN_TOKEN.")
    ap.add_argument("--folder-outline", metavar="HEX",
                    default=DEFAULT_FOLDER_OUTLINE,
                    help=f"Outline color of the folder tiles on the index, as "
                         f"a hex value like {DEFAULT_FOLDER_OUTLINE}. The tiles "
                         f"keep the page's own background; only the folder "
                         f"shape is colored. A color too dark to see against "
                         f"that background is lifted until it is.")
    ap.add_argument("--view", choices=("folders", "all"), default="folders",
                    help="Which view the gallery opens on. 'folders' shows an "
                         "index of folders to pick from; 'all' puts every "
                         "photograph on one page. A visitor can switch either "
                         "way, and their choice is remembered.")
    ap.add_argument("--no-tags", action="store_true",
                    help="Publish the gallery without tagging: no tag box under the "
                         "photographs, no Save tags or Load tags, and no tags in "
                         "the search box.")
    ap.add_argument("--show-hidden", action="store_true",
                    help="Include the photographs hidden with the hide box, along with the "
                         "hide boxes, the Visible and Hidden buttons and a button to save "
                         "your choices. Without it they are never published. Anyone who can "
                         "open the page can see them, so it asks first. Photographs in a "
                         f"{ps.HIDE_DIR_NAME} folder are never included.")
    ap.add_argument("--all-photos", action="store_true",
                    help="Publish every rating, not only TOP PICK and STRONG: adds the MAYBE "
                         "and LOW photographs and a button for each. It asks first. "
                         "Near-duplicates and hidden photographs are still left out.")
    ap.add_argument("--insecure-http", action="store_true",
                    help="Allow a plain http:// site or heart endpoint. Off by "
                         "default: it sends the Admin API key in the clear.")
    ap.add_argument("--limit", type=int, help="Only publish the top N photographs")
    ap.add_argument("--access", choices=ACCESS_LEVELS,
                    help="Who may open the gallery: public, members (anyone signed "
                         "in), paid (paying members), or tiers (the ones named by "
                         "--tiers). Ghost enforces it, and a visitor without access "
                         "sees your theme's sign-in prompt. A new page is public "
                         "unless this says otherwise; republishing WITHOUT it leaves "
                         "an existing page's access exactly as it is. The photographs "
                         "themselves stay reachable by direct link - see the README.")
    ap.add_argument("--tiers", metavar="NAMES",
                    help="With --access tiers: the tiers that may open the gallery, "
                         "by name or slug, comma-separated - e.g. \"Gold,Silver\"")
    s3g = ap.add_argument_group(
        "S3-compatible image hosting",
        "Upload the gallery's images to a private bucket - Backblaze B2, Amazon "
        "S3 or another S3-compatible service - instead of Ghost's storage. The "
        "image Worker in worker/ serves them, only to visitors Ghost would show "
        "the gallery to. Needs boto3: pip install -r requirements-s3.txt. Setup: "
        "worker/IMAGES.md.")
    s3g.add_argument("--s3-upload", metavar="BUCKET/FOLDER",
                     help="Upload images to this bucket and folder, e.g. "
                          "my-gallery/photo-scout (s3:// in front is optional). "
                          "Without it, images go to Ghost as usual.")
    s3g.add_argument("--s3-profile", metavar="NAME",
                     help="Profile in ~/.aws/credentials and ~/.aws/config holding "
                          "the bucket's key and endpoint. Otherwise the standard "
                          "AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY variables.")
    s3g.add_argument("--s3-endpoint", metavar="URL",
                     help="The service's S3 endpoint when the profile does not set "
                          "one, e.g. https://s3.us-west-004.backblazeb2.com. Leave "
                          "it out for Amazon S3.")
    s3g.add_argument("--s3-provider", choices=("aws", "b2", "s3"),
                     help="Which kind of service it is, when the endpoint does not "
                          "make that obvious. Normally worked out for you.")
    s3g.add_argument("--s3-image-url", metavar="URL",
                     help=f"Where the gallery loads images from (default "
                          f"{'/psc-img'} on your site - the image Worker's route).")
    s3g.add_argument("--s3-check", action="store_true",
                     help="Test the bucket and the Worker end to end - upload a "
                          "test file, fetch it back through the Worker, delete "
                          "it, read the bucket's rules - then stop. Needs "
                          "--s3-upload; no Ghost key or scores database.")
    s3g.add_argument("--s3-delete", nargs="?", const="list",
                     choices=("list", "soft", "delete", "force"),
                     help="After publishing, look in this gallery's bucket folder for "
                          "files it no longer uses, files that are not Photo "
                          "Scout's, and old --s3-check files. 'list' (the default "
                          "when no value is given) shows them, and what the bucket's "
                          "versioning and lifecycle rules do with a delete; 'soft' "
                          "deletes them the bucket's usual way, recoverable where it "
                          "keeps versions; 'delete' erases every version now; 'force' "
                          "erases them even past the more-than-half warning. Each "
                          "asks first. Other galleries' folders are never touched.")
    ap.add_argument("--ghost-cleanup", nargs="?", const="", metavar="{list,forget}",
                    help="Clear gallery images Photo Scout uploaded to a self-hosted "
                         "Ghost that no post or page uses anymore. On its own it "
                         "explains the options: 'list' shows them and writes a script "
                         "to run on the server, which moves them out of Ghost's "
                         "content folder; 'forget' then drops them from the upload "
                         "record. Runs instead of publishing.")
    ap.add_argument("--new-gallery", action="store_true",
                    help="When the gallery that was at --slug has been renamed in Ghost: "
                         "make a new, separate one at --slug, without asking. Without it, "
                         "the run asks which you want.")
    ap.add_argument("--list-galleries", action="store_true",
                    help="List the galleries published from this computer, then stop. "
                         "Needs nothing else. Add --site, with the Ghost key set, to see "
                         "which are published, renamed or deleted; add --s3-upload to see "
                         "what is in the bucket and what is unused. Deletes nothing.")
    ap.add_argument("--yes", "-y", action="store_true",
                    help="Answer yes to any question the run would stop to ask, such "
                         "as confirming --s3-delete, so it can run unattended, e.g. "
                         "from a scheduled task. It never replaces a page Photo Scout "
                         "did not make. Use with caution.")
    ap.add_argument("--dry-run", action="store_true",
                    help="Build everything and write the HTML locally, but upload "
                         "nothing and touch nothing in Ghost")
    ap.add_argument("--emit-html", metavar="FILE",
                    help="Also write the generated gallery to a local file for "
                         f"inspection. A --dry-run without it writes {DRYRUN_HTML}")
    args = ap.parse_args(argv)
    ps.printable_output()

    if args.ghost_cleanup == "":
        import photo_scout_ghost_cleanup as gc
        print(gc.EXPLAIN)
        return 0
    if args.ghost_cleanup not in (None, "list", "forget"):
        ap.error(f"argument --ghost-cleanup: invalid choice: {args.ghost_cleanup!r} "
                 "(choose from 'list', 'forget')")
    if not args.site and not args.list_galleries:
        ap.error("the following arguments are required: --site")
    for flag, value in (("--site", args.site), ("--admin-url", args.admin_url)):
        parts = urllib.parse.urlparse(value or "https://x")
        if parts.scheme not in ("http", "https") or not parts.netloc:
            ap.error(f"{flag} must be a web address starting https://, "
                     f"got {shown(value, 80)!r}")
    if args.hearts_url and not args.hearts_url.startswith("/"):
        parts = urllib.parse.urlparse(args.hearts_url)
        if parts.scheme not in ("http", "https") or not parts.netloc:
            ap.error("--hearts-url must be a path on the site, like /api/hearts, "
                     "or a web address starting https://")

    # Written into the page's stylesheet, so it is checked before anything is
    # built or uploaded. folder_palette rebuilds the string from parsed
    # numbers, so a value carrying CSS of its own cannot survive the trip -
    # this is only here so a typo reads as a sentence rather than a traceback.
    if not ps.outline_ok(args.folder_outline):
        ps.log(f"ERROR: --folder-outline {args.folder_outline!r} is not a color.")
        ps.log("       Wanted a hex value like #b09468 or #b96, and nothing else.")
        return 2

    # The two flags only make sense together; caught before anything uploads.
    if args.access == "tiers" and not (args.tiers or "").strip():
        ps.log("ERROR: --access tiers needs --tiers to say which ones, "
               "e.g. --tiers \"Gold,Silver\".")
        return 2
    if args.tiers and args.access != "tiers":
        ps.log("ERROR: --tiers only applies with --access tiers.")
        return 2

    if args.list_galleries:
        alongside = [f for f, v in (("--ghost-cleanup", args.ghost_cleanup),
                                    ("--s3-check", args.s3_check), ("--s3-delete", args.s3_delete),
                                    ("--new-gallery", args.new_gallery),
                                    ("--hearts-register-only", args.hearts_register_only),
                                    ("--dry-run", args.dry_run), ("--emit-html", args.emit_html))
                     if v]
        if alongside:
            ps.log(f"ERROR: --list-galleries runs on its own, instead of publishing. "
                   f"Leave out {', '.join(alongside)}.")
            return 2
    if args.ghost_cleanup:
        alongside = [f for f, v in (("--s3-upload", args.s3_upload), ("--s3-check", args.s3_check),
                                    ("--s3-delete", args.s3_delete),
                                    ("--hearts-register-only", args.hearts_register_only),
                                    ("--dry-run", args.dry_run), ("--emit-html", args.emit_html))
                     if v]
        if alongside:
            ps.log(f"ERROR: --ghost-cleanup runs on its own, instead of publishing. "
                   f"Leave out {', '.join(alongside)}.")
            return 2
        return run_ghost_cleanup(args)

    # The S3 flags, all settled before anything is read or sent.
    s3_dest = None
    s3_extras = [f for f, v in (("--s3-profile", args.s3_profile),
                                ("--s3-endpoint", args.s3_endpoint),
                                ("--s3-provider", args.s3_provider),
                                ("--s3-image-url", args.s3_image_url),
                                ("--s3-check", args.s3_check),
                                ("--s3-delete", args.s3_delete)) if v]
    if s3_extras and not args.s3_upload:
        ps.log(f"ERROR: {', '.join(s3_extras)} only "
               f"appl{'ies' if len(s3_extras) == 1 else 'y'} with --s3-upload, which "
               "names the bucket.")
        return 2
    if args.s3_delete and args.s3_check:
        ps.log("ERROR: --s3-check only tests the setup and publishes nothing, so "
               "there is nothing for --s3-delete to do.")
        return 2
    if args.s3_delete in ("soft", "delete", "force") and args.dry_run:
        ps.log(f"ERROR: --s3-delete {args.s3_delete} deletes, and a dry run changes "
               "nothing. --s3-delete list shows what it would remove.")
        return 2
    if args.s3_upload:
        import photo_scout_s3 as s3
        try:
            s3_dest = s3.parse_destination(args.s3_upload)
        except ValueError as exc:
            ps.log(f"ERROR: --s3-upload {shown(args.s3_upload)!r}: {exc}.")
            return 2
        if not args.s3_check and not args.list_galleries and not s3.SLUG_RE.fullmatch(args.slug):
            ps.log(f"ERROR: --slug {shown(args.slug)!r} cannot name a bucket folder. "
                   "Use lower-case letters, digits and hyphens, as Ghost does.")
            return 2
        if args.s3_endpoint and plaintext_endpoint(args.s3_endpoint) \
                and not args.insecure_http:
            ps.log(f"ERROR: {args.s3_endpoint} is plain http, and would carry the "
                   "bucket key's signatures in the clear.")
            ps.log("       Use https, or --insecure-http if the network is yours.")
            return 2
        site_host = urllib.parse.urlparse(args.site or "").netloc.lower()
        img_host = urllib.parse.urlparse(args.s3_image_url or "").netloc.lower()
        if img_host and img_host != site_host:
            ps.log(f"WARNING: --s3-image-url is on {img_host}, not {site_host}. Ghost's "
                   "sign-in cookie only goes to")
            ps.log("         its own domain, so a members-only gallery's photographs "
                   "will not load from there.")

    if args.list_galleries:
        return list_galleries(args, s3_dest)

    if args.s3_check:
        try:
            store = s3.S3Store(*s3_dest, profile=args.s3_profile,
                               endpoint=args.s3_endpoint, provider=args.s3_provider)
        except s3.S3Error as exc:
            ps.log(f"ERROR: {exc}")
            return 2
        base = s3.image_base(args.s3_image_url)
        if base.startswith("/"):
            base = args.site.rstrip("/") + base
        return s3.run_check(store, base, args.user_agent, ps.log)

    out_dir = Path(args.out).expanduser().resolve() if args.out else ps.DEFAULT_OUT_DIR
    scores = out_dir / "scores.sqlite3"
    if not scores.exists():
        ps.log(f"ERROR: no scores database at {scores}")
        ps.log("       Run photo_scout.py first, or pass --out.")
        return 2

    admin_key = args.key or os.environ.get("GHOST_ADMIN_KEY")
    hearts_token = args.hearts_token or os.environ.get("HEARTS_ADMIN_TOKEN")
    # --hearts-register-only talks to the heart service and nothing else, so a
    # Ghost key would be pointless ceremony.
    no_key = not admin_key and not args.dry_run and not args.hearts_register_only
    # Without it the page would get heart buttons that fail on every new
    # photograph, found out only after everything has been uploaded.
    no_token = bool(args.hearts_url) and not hearts_token and not args.dry_run
    if no_key:
        ps.log("ERROR: an Admin API key is required (--key or GHOST_ADMIN_KEY).")
        ps.log("       Ghost admin -> Settings -> Advanced -> Integrations -> Add")
        ps.log("       custom integration, then copy the ADMIN API key.")
        ps.log("       bash/zsh    export GHOST_ADMIN_KEY='<id>:<secret>'")
        # Named explicitly because 'export' fails silently in PowerShell: the
        # variable is never set and the next run reports this same error.
        ps.log("       PowerShell  $env:GHOST_ADMIN_KEY = \"<id>:<secret>\"")
        ps.log("       Either way it lasts only for that terminal session.")
        ps.log("       Use --dry-run to preview without a key at all.")
    if no_token:
        ps.log("ERROR: --hearts-url needs the heart service's admin token")
        ps.log("       (--hearts-token or HEARTS_ADMIN_TOKEN).")
        ps.log("       It is the HEARTS_ADMIN_TOKEN line in the .env file beside the")
        ps.log("       service's docker compose file.")
        ps.log("       bash/zsh    export HEARTS_ADMIN_TOKEN='<token>'")
        ps.log("       PowerShell  $env:HEARTS_ADMIN_TOKEN = \"<token>\"")
        ps.log("       Either way it lasts only for that terminal session.")
        if not args.hearts_register_only:
            ps.log("       Leave out --hearts-url to publish without heart buttons.")
    if no_key or no_token:
        return 2

    # Fail on a malformed key now, rather than after uploading nothing and
    # surfacing a raw ValueError traceback from deep in the request path.
    if admin_key:
        try:
            ghost_jwt(admin_key)
        except ValueError as exc:
            ps.log(f"ERROR: {exc}")
            ps.log("       Wanted: the ADMIN API key, 89 characters, one colon,")
            ps.log("       shaped '<24-hex id>:<64-hex secret>'.")
            ps.log(f"       Got:    {len(admin_key)} characters, "
                   f"{admin_key.count(':')} colon(s).")
            # The two mistakes this catches in practice. Neither is obvious from
            # the key alone, and both look plausible in the Ghost admin panel.
            if ":" not in admin_key and len(admin_key) == 26:
                ps.log("       That looks like the CONTENT API key, which is "
                       "read-only and cannot upload.")
            elif ":" not in admin_key and len(admin_key) == 64:
                ps.log("       That looks like the secret half on its own - the "
                       "'<id>:' prefix is missing.")
            return 2

    admin_url = (args.admin_url or args.site).rstrip("/")

    # Refuse before anything is sent, not after. Both of these carry a
    # credential that grants write access.
    unsafe = []
    if not args.dry_run and not args.hearts_register_only \
            and plaintext_endpoint(admin_url):
        unsafe.append(("the Ghost Admin API key", admin_url))
    hearts_base = args.hearts_url
    if hearts_base.startswith("/"):
        hearts_base = args.site.rstrip("/") + hearts_base
    if hearts_base and hearts_token and plaintext_endpoint(hearts_base):
        unsafe.append(("the heart admin token", hearts_base))
    if unsafe and not args.insecure_http:
        for what, where in unsafe:
            ps.log(f"ERROR: {where} is plain http, and publishing would send "
                   f"{what} over it in the clear.")
        ps.log("       Use https, or --insecure-http if you are certain the "
               "network in between is yours.")
        return 2
    if unsafe:
        for _, where in unsafe:
            ps.log(f"WARNING: sending a credential in the clear to {where} "
                   "(--insecure-http)")

    ps.log(f"Site:   {args.site}"
           + (f"  (Admin: {admin_url})" if admin_url != args.site.rstrip("/") else ""))
    ps.log(f"Output: {out_dir}")
    if args.dry_run:
        ps.log("DRY RUN - nothing will be uploaded or changed in Ghost")

    if ps.from_older_version(out_dir):
        ps.log("       Nothing was published.")
        return 2

    # One gallery showing two libraries would be a surprise, and a photograph in
    # each with the same path within it would be taken for the same one.
    if ps.mixed_libraries(out_dir):
        ps.log("       Nothing was published. Score each into its own folder with "
               "photo_scout.py --out,")
        ps.log("       then publish with the same --out.")
        return 2

    hides: dict = {}
    try:
        items = load_shortlist(scores, out_dir, hides=hides, all_photos=args.all_photos)
    except ps.LibraryUnreadable as exc:
        ps.explain_library_unreadable(exc)
        return 2
    except ps.TagsUnreadable as exc:
        ps.log(f"ERROR: {exc}.")
        ps.log("       Nothing was published: without it, there's no telling which "
               "photographs it hides.")
        ps.log(f"       Put a good copy of {ps.TAGS_FILE} in {out_dir}, or remove it if you "
               "don't use it.")
        return 2
    except LibraryUnreachable as exc:
        for folder in exc.folders:
            ps.log(f"ERROR: the photo library {folder} can't be reached - is the drive "
                   "connected?")
        ps.log("       Nothing was published. Without the library, there's no telling which")
        ps.log("       photographs have been hidden, moved or deleted since the last scan.")
        ps.log("       Connect it and publish again.")
        return 2
    held = hides["items"]
    show_hidden = args.show_hidden
    if show_hidden:
        for i in held:
            i["hidden"] = True
        items = sorted(items + held, key=lambda i: -i["score"])
    if args.limit:
        items = items[: args.limit]
    if not items:
        ps.log("Nothing to publish: no " + ("" if args.all_photos else "TOP PICK or STRONG ")
               + "photographs in the database.")
        ps.log("If the library is fully scored, the bands may need fitting - "
               "run photo_scout.py --calibrate.")
        return 1

    # Fixing only the allowlist: no uploads, no Ghost call, no page rewritten.
    # Republishing an entire gallery to correct one list is heavy-handed, and
    # this is the failure people actually hit.
    if args.hearts_register_only:
        if not args.hearts_url:
            ps.log("ERROR: --hearts-register-only needs --hearts-url too, so it "
                   "knows where the service is.")
            return 2
        if not register_hearts(args, items):
            ps.log("ERROR: the allowlist was not updated. The Ghost page was not touched.")
            return 1
        ps.log("Allowlist updated. The Ghost page was not touched.")
        return 0

    # Hidden before, and not now.
    back = [i for i in items if i["photo_id"] in hides["back"]]
    plan = plan_for(args, items, len(held), back)

    manifest_path = Path(args.manifest).expanduser().resolve() if args.manifest \
        else HERE / PUBLISH_DB
    if manifest_path.parent == out_dir:
        ps.log(f"WARNING: the manifest at {manifest_path} sits inside the photo_scout")
        ps.log("         output directory, which `photo_scout.py --reset` deletes.")
        ps.log("         Losing it means re-uploading every image as a duplicate.")
    manifest = Manifest(manifest_path)
    opened.append(manifest)
    client = None if args.dry_run else GhostClient(admin_url, admin_key,
                                                   user_agent=args.user_agent)

    # Who may open it, settled before a single image is uploaded: a misspelled
    # tier should cost a second, not an upload run.
    tier_ids = []
    if args.access in ("paid", "tiers") and args.dry_run:
        ps.log("NOTE: tiers are not checked in a dry run.")
    elif args.access in ("paid", "tiers"):
        try:
            tiers = client.list_tiers()
        except GhostError as exc:
            if args.access == "tiers":
                ps.log("ERROR: could not read the site's tiers, so --tiers cannot "
                       "be matched to them.")
                ps.log(f"       {str(exc).splitlines()[0]}")
                return 2
            tiers = None
            ps.log("WARNING: could not read the site's tiers to check that anyone "
                   "can be a paid member.")
        if args.access == "tiers":
            tier_ids, unknown = resolve_tiers(tiers, args.tiers)
            if unknown or not tier_ids:
                names = ", ".join(shown(t.get("name", t.get("slug", "?")), 60)
                                  for t in usable_tiers(tiers)) or "none"
                missing = (", ".join(f'"{shown(u, 60)}"' for u in unknown)
                           or f'"{shown(args.tiers)}"')
                ps.log(f"ERROR: no active tier called {missing}.")
                ps.log(f"       This site's tiers: {names}")
                return 2
        elif tiers is not None and not any(
                t.get("type") == "paid" and t.get("active", True) for t in tiers):
            ps.log("WARNING: this site has no active paid tier, so nobody can be a "
                   "paid member and nobody will be able to open the gallery.")
    site = gal.site_key(args.site)
    store, place = None, ""
    if s3_dest:
        bucket, folder = s3_dest
        # A dry run sends nothing - except that --s3-delete list has to read the
        # bucket's listing to show anything, which changes nothing either.
        if not args.dry_run or args.s3_delete:
            try:
                store = s3.S3Store(bucket, folder, profile=args.s3_profile,
                                   endpoint=args.s3_endpoint, provider=args.s3_provider)
            except s3.S3Error as exc:
                ps.log(f"ERROR: {exc}")
                return 2
        place = s3.destination_id(store.endpoint if store else (args.s3_endpoint or ""),
                                  bucket, folder, "")

    # What is at this address already, before anything is uploaded. Reading the page
    # changes nothing, so a dry run looks as well, if it has the key.
    def upload(name: str) -> list[str]:
        try:
            sizes = upload_size(manifest, items, store, place + name if place else "",
                                folder if s3_dest else "", name)
        except Exception as exc:        # the upload itself will say what is wrong
            ps.log(f"NOTE: could not work out what to upload: {str(exc).splitlines()[0][:160]}")
            return []
        return upload_lines(sizes, f"{bucket}/{s3.object_key(folder, name)[:-1]}" if s3_dest else "Ghost")

    looker = client
    if args.dry_run and admin_key and (args.insecure_http or not plaintext_endpoint(admin_url)):
        looker = GhostClient(admin_url, admin_key, timeout=20, user_agent=args.user_agent)
    try:
        spot = find_spot(looker, manifest, args, site, place, plan, upload)
    except (GhostError, OSError) as exc:
        if not args.dry_run:
            raise
        ps.log(f"NOTE: could not check /{args.slug}/ in Ghost: {str(exc).splitlines()[0]}")
        spot = find_spot(None, manifest, args, site, place, plan, upload, "Ghost did not answer")
    if not spot:
        return 1

    gate_url = ""
    if s3_dest:
        if store:
            ps.log(f"Images: {store.describe}")
            warnings, note = store.lifecycle_warnings()
            for w in warnings:
                ps.log(f"WARNING: {w}")
            if note:
                ps.log(f"NOTE: {note}. Make sure no rule archives or expires this folder.")
        dest = place + spot.folder
        base = s3.image_base(args.s3_image_url)
        gate_url = f"{base}/{spot.folder}/_pass"
        where = "in the bucket"
        try:
            stats = publish_images_s3(store, manifest, items, dest=dest, folder=folder,
                                      slug=spot.folder, base=base, dry_run=args.dry_run)
        except s3.S3Error as exc:
            ps.log(f"ERROR: {exc}")
            ps.log("       Run with --s3-check to test the bucket and the Worker.")
            return 2
    else:
        where = "in Ghost"
        stats = publish_images(client, manifest, items, args.dry_run)
    if stats["would_upload"]:
        ps.log(f"Images: {stats['would_upload']:,} would be uploaded, "
               f"{stats['reused']:,} already {where}"
               + (f", {stats['missing']} missing locally" if stats["missing"] else ""))
    else:
        ps.log(f"Images: {stats['uploaded']:,} uploaded, {stats['reused']:,} already {where}"
               + (f", {stats['missing']} missing locally" if stats["missing"] else ""))
    if stats["bytes"]:
        ps.log(f"        {stats['bytes']/1e6:.1f} MB transferred")

    if args.hearts_url:
        if args.dry_run:
            # Never contact the service during a dry run - but do say plainly
            # what a real run would or would not do.
            if hearts_token:
                ps.log(f"Hearts: {len(items)} photographs would be registered "
                       f"at {args.hearts_url}")
            else:
                ps.log("WARNING: no heart admin token (--hearts-token or "
                       "HEARTS_ADMIN_TOKEN).")
                ps.log("         A real publish with --hearts-url stops without one.")
        else:
            register_hearts(args, items)

    page_title, title_size, title_note = resolve_title(args.title, args.title_size)
    if title_note:
        ps.log(f"Title:  {title_note}")

    gallery = build_gallery_html(items, bleed=(args.width == "full"),
                                 max_width=args.max_width, col_width=args.column_width,
                                 gap=args.gap, title_size=title_size,
                                 hearts_url=args.hearts_url or "",
                                 view=args.view,
                                 folder_outline=args.folder_outline,
                                 gate_url=gate_url, gallery_slug=spot.folder,
                                 no_tags=args.no_tags, show_hidden=show_hidden,
                                 all_photos=args.all_photos, name=spot.name, was=spot.was)

    if args.emit_html or args.dry_run:
        # The local page always renders from the files on disk, so it must live
        # in out_dir for thumbs/ and previews/ to resolve beside it.
        dest = Path(args.emit_html) if args.emit_html else out_dir / DRYRUN_HTML
        if dest.parent.resolve() != out_dir.resolve():
            ps.log(f"NOTE: {dest.name} must sit in {out_dir} for its images to "
                   f"resolve; writing it there instead.")
            dest = out_dir / dest.name
        local_gallery = build_gallery_html(items, local=True,
                                           bleed=(args.width == "full"),
                                           max_width=args.max_width,
                                           col_width=args.column_width,
                                           gap=args.gap,
                                           title_size=title_size,
                                           hearts_url=args.hearts_url or "",
                                           view=args.view,
                                           folder_outline=args.folder_outline,
                                           no_tags=args.no_tags, show_hidden=show_hidden,
                                 all_photos=args.all_photos)
        dest.write_text(
            "<!doctype html><meta charset='utf-8'>"
            # Ghost's own theme supplies this on the published page. The
            # standalone preview needs its own, or a phone lays it out at 980px
            # and the grid never reflows.
            "<meta name='viewport' content='width=device-width, initial-scale=1'>"
            "<title>Ghost gallery preview</title>"
            "<body style='margin:0;background:#111'>" + local_gallery,
            encoding="utf-8")
        ps.log(f"Preview: {dest}")
        ps.log("         renders from your local thumbs/ and previews/ - the "
               "published page looks identical, served by Ghost")

    if args.dry_run:
        if s3_dest and args.s3_delete:
            try:
                plan = removal_plan(s3, store, folder, spot.folder, stats["keys"], "list")
            except s3.S3Error as exc:
                ps.log(f"ERROR: {exc}")
                return 2
            run_removal(store, plan, "list", args.yes, dry_run=True)
        ps.log("Dry run complete. Re-run with --key to publish.")
        return 0

    lexical = lexical_with_html_card(gallery)
    go_on, existing = still_clear(client, spot, args)
    if not go_on:
        return 1
    if existing:
        was = existing.get("visibility") or "public"
        page = client.update_page(existing, page_title, lexical, args.status,
                                  args.description, access_fields(args.access, tier_ids))
        done = "UPDATED"
    else:
        was = None
        # A new page is public unless --access says otherwise - sent explicitly,
        # so a site whose default for new content is members-only still gets
        # the gallery its owner asked for.
        page = client.create_page(args.slug, page_title, lexical, args.status,
                                  args.description,
                                  access_fields(args.access or "public", tier_ids))
        done = "CREATED"
    now = page.get("visibility") or args.access or was or "public"

    for record, there in spot.moved:
        manifest.galleries.moved(record, there)
    manifest.galleries.save(site, page, images="bucket" if s3_dest else "ghost",
                            dest=place + spot.folder if s3_dest else "", access=now, was=spot.was)

    show()
    show(f"  {done}   {args.site.rstrip('/')}/{page['slug']}/", "done")
    show()
    show(f"    {state(len(items), page['status'], now)}"
         + (f" (was {OPEN_TO.get(was, 'limited access')})" if was and was != now else ""))
    if page["status"] == "draft":
        show("    Publish it from Ghost admin when you're happy with it")
    show()
    if done == "CREATED" and page["slug"] != args.slug:
        tell(f"Ghost changed the address from /{args.slug}/, which something else uses", "!")

    # Bringing a photograph back counts as confirmed only once the page is up.
    confirmed = ({p for i in back for p in hides["back"][i["photo_id"]]}
                 if page["status"] == "published" else set())
    ps.save_hide_record(out_dir, hides["hidden"], hides["returned"] - confirmed)

    # The images Ghost holds outlive the page. A bucket's are covered below.
    left = 0 if show_hidden else sum(1 for pid in (i["photo_id"] for i in held)
               if manifest.get(pid, "thumb") or manifest.get(pid, "preview"))
    if left:
        tell(f"{left:,} hidden photo(s) were uploaded to Ghost earlier. They are off the page, but their "
             "images still open by direct link. On a self-hosted Ghost, --ghost-cleanup list shows how "
             "to clear them", "!")

    if show_hidden:
        after_show_hidden(len(held), out_dir, bool(s3_dest), args.no_tags)

    # Only now, with the page saved, is it safe to say what it no longer uses.
    if s3_dest:
        rc = 0
        try:
            others = shared_with(client, spot.folder, page["id"]) \
                if args.s3_delete in ("soft", "delete", "force") else []
            if others is None:
                ps.log("ERROR: the gallery is published, but nothing was deleted: the site's other "
                       "pages could not be")
                ps.log("       checked for images from this folder.")
                rc = 1
            elif others:
                ps.log(f"Delete: nothing was deleted, because {', '.join(others)} also uses images "
                       f"from {bucket}/{s3.object_key(folder, spot.folder)}")
            else:
                plan = removal_plan(s3, store, folder, spot.folder, stats["keys"], args.s3_delete)
                rc = run_removal(store, plan, args.s3_delete, args.yes, dry_run=False)
        except s3.S3Error as exc:
            ps.log(f"ERROR: the gallery is published, but --s3-delete failed: {exc}")
            return 1
        note_left_behind(client, manifest, store, site, place, page["id"])
        return rc
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except GhostError as exc:
        ps.log(f"Ghost API error:\n{exc}")
        sys.exit(1)
    except KeyboardInterrupt:
        ps.log("Interrupted. Uploads already recorded in the manifest are kept.")
        sys.exit(130)

#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Brian's Life LLC
# Part of Photo Scout. See the LICENSE file for terms.
"""
photo_scout_s3.py - S3-compatible image hosting for the Ghost publisher.

Used by photo_scout_ghost.py when it is given --s3-upload. The gallery's
thumbnails and previews go to a private bucket - Backblaze B2, Amazon S3, or
any other S3-compatible service - instead of Ghost's own storage, and the
image Worker in worker/ serves them to visitors Ghost would show the gallery
to. The local report is unaffected.

Needs boto3, which is optional for everything else in Photo Scout:

    pip install -r requirements-s3.txt

Credentials come from the standard AWS places - a named profile in
~/.aws/credentials (--s3-profile), or AWS_ACCESS_KEY_ID and
AWS_SECRET_ACCESS_KEY - and are never taken on the command line. Backblaze
application keys work the same way. Only the key ID is ever printed, and only
part of it.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

PROVIDER_NAMES = {"aws": "Amazon S3", "b2": "Backblaze B2", "s3": "S3-compatible"}
DEFAULT_IMAGE_PATH = "/psc-img"

# Gallery images change name when their content does, so they can be cached
# for a year by Cloudflare and by browsers alike.
IMAGE_CACHE_CONTROL = "public, max-age=31536000, immutable"

_BUCKET = re.compile(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
_FOLDER_SEG = re.compile(r"[A-Za-z0-9._-]{1,100}")
# The same shape the image Worker accepts. Ghost's own slugs always fit it.
SLUG_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,189}[a-z0-9])?")
_B2_ENDPOINT = re.compile(r"^https?://s3\.([a-z0-9-]+)\.backblazeb2\.com/?$", re.I)

# What a gallery image uploaded by --s3-upload is called, and how old a
# --s3-check test file must be before --s3-delete treats it as left behind (a
# check running at that moment must not have its file deleted under it).
IMAGE_NAME = re.compile(r"psc-[0-9a-f]{16}-[0-9a-f]{8}-[tp]\.jpg")
CHECK_LEFTOVER_AGE = 3600

# Storage classes a web page cannot be served from, or should not be.
_UNREADABLE = {"GLACIER", "DEEP_ARCHIVE"}
_BILLED_PER_VIEW = {"GLACIER_IR", "STANDARD_IA", "ONEZONE_IA"}


class S3Error(RuntimeError):
    """A problem worth one clear sentence rather than a traceback."""


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

def parse_destination(text: str) -> tuple[str, str]:
    """
    'bucket/folder', 's3://bucket/folder' or just 'bucket' -> (bucket, folder).

    The folder may be nested ('photos/gallery') or empty. Anything that could
    climb out of it - '..', empty segments, odd characters - is refused.
    """
    raw = (text or "").strip()
    if raw.lower().startswith("s3://"):
        raw = raw[5:]
    raw = raw.strip("/")
    bucket, _, folder = raw.partition("/")
    if not _BUCKET.fullmatch(bucket) or ".." in bucket:
        raise ValueError(f"{bucket or '(empty)'!r} is not a bucket name: 3-63 "
                         "characters, lower-case letters, digits, dots and hyphens")
    segs = [s for s in folder.split("/")] if folder else []
    for s in segs:
        if s in (".", "..") or not _FOLDER_SEG.fullmatch(s):
            raise ValueError(f"{folder!r} is not a usable folder: letters, digits, "
                             "dots, hyphens and underscores, separated by /")
    return bucket, "/".join(segs)


def detect_provider(endpoint_url: Optional[str], override: Optional[str] = None) -> str:
    """aws, b2 or s3 (anything else that speaks the S3 API)."""
    if override:
        return override
    host = re.sub(r"^https?://", "", (endpoint_url or "").lower()).split("/")[0].split(":")[0]
    if not host or host == "amazonaws.com" or host.endswith(".amazonaws.com"):
        return "aws"
    if host.endswith(".backblazeb2.com"):
        return "b2"
    return "s3"


def b2_region(endpoint_url: Optional[str]) -> Optional[str]:
    m = _B2_ENDPOINT.match(endpoint_url or "")
    return m.group(1).lower() if m else None


def object_name(photo_id: str, kind: str, digest: str) -> str:
    """psc-<photo id>-<first 8 hex of the content hash>-<t|p>.jpg"""
    suffix = {"thumb": "t", "preview": "p"}[kind]
    return f"psc-{photo_id}-{digest[:8]}-{suffix}.jpg"


def object_key(folder: str, slug: str, name: str = "") -> str:
    return "/".join(p for p in (folder, slug, name) if p) + ("" if name else "/")


def destination_id(endpoint_url: str, bucket: str, folder: str, slug: str) -> str:
    """What the upload records are kept under: one bucket folder per gallery."""
    host = re.sub(r"^https?://", "", (endpoint_url or "aws").lower()).rstrip("/")
    return f"{host}|{bucket}|{folder}|{slug}"


def image_base(image_url: Optional[str]) -> str:
    """Where the gallery loads images from: site-relative by default."""
    base = (image_url or DEFAULT_IMAGE_PATH).strip()
    return base.rstrip("/") or DEFAULT_IMAGE_PATH


def mask_key_id(key_id: str) -> str:
    k = key_id or ""
    return f"{k[:4]}...{k[-2:]}" if len(k) > 8 else "(set)"


# ---------------------------------------------------------------------------
# The bucket
# ---------------------------------------------------------------------------

def _client_error(exc) -> str:
    resp = getattr(exc, "response", None)
    err = (resp.get("Error") or {}) if isinstance(resp, dict) else {}
    code = err.get("Code") or type(exc).__name__
    msg = (err.get("Message") or str(exc) or "").splitlines()[0][:200]
    return f"{code}: {msg}" if msg and msg != code else code


class S3Store:
    """One bucket, reached with one key. Uploads, lists, and reads its rules."""

    def __init__(self, bucket: str, folder: str, profile: Optional[str] = None,
                 endpoint: Optional[str] = None, provider: Optional[str] = None):
        try:
            import boto3
            from botocore.config import Config
            from botocore.exceptions import ProfileNotFound
        except ImportError:
            raise S3Error("--s3-upload needs boto3, which is not installed. "
                          "Install it with: pip install -r requirements-s3.txt") from None
        self.bucket, self.folder = bucket, folder
        try:
            session = boto3.Session(profile_name=profile) if profile else boto3.Session()
        except ProfileNotFound:
            raise S3Error(f"no profile called {profile!r} in your AWS config files "
                          "(~/.aws/config and ~/.aws/credentials)") from None
        creds = session.get_credentials()
        if creds is None or not creds.access_key:
            raise S3Error("no credentials for the bucket. Put them in a profile in "
                          "~/.aws/credentials and pass --s3-profile, or set "
                          "AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY.")
        self.key_id = creds.access_key

        def make(style: str, region: Optional[str]):
            kwargs = {"retries": {"max_attempts": 5, "mode": "standard"},
                      "s3": {"addressing_style": style}}
            try:
                # Newer SDKs add checksum headers to every request, which some
                # S3-compatible services reject. Asking for them only where the
                # API requires them works everywhere, AWS included.
                cfg = Config(request_checksum_calculation="when_required",
                             response_checksum_validation="when_required", **kwargs)
            except TypeError:
                cfg = Config(**kwargs)      # an SDK that predates the setting
            return session.client("s3", endpoint_url=endpoint or None,
                                  region_name=region, config=cfg)

        # The endpoint may come from the profile rather than a flag, so a first
        # client is made just to learn it; making one sends nothing.
        region = session.region_name or b2_region(endpoint)
        probe = make("auto", region)
        self.endpoint = probe.meta.endpoint_url
        self.provider = detect_provider(self.endpoint, provider)
        if self.provider == "aws":
            self.client = probe
        else:
            self.client = make("path", region or b2_region(self.endpoint) or "us-east-1")
        self.region = self.client.meta.region_name

    @property
    def describe(self) -> str:
        where = self.endpoint.split("://", 1)[-1].rstrip("/")
        return (f"{PROVIDER_NAMES[self.provider]} ({where}), bucket {self.bucket}"
                + (f", folder {self.folder}" if self.folder else "")
                + f", key {mask_key_id(self.key_id)}")

    def _call(self, what: str, fn, **kw):
        try:
            return fn(**kw)
        except Exception as exc:     # botocore's errors share no useful base
            raise S3Error(f"{what} failed - {_client_error(exc)}") from None

    def list_objects(self, prefix: str) -> dict:
        """Every file under prefix: key -> (size in bytes, last modified)."""
        out, token = {}, None
        while True:
            kw = {"Bucket": self.bucket, "Prefix": prefix, "MaxKeys": 1000}
            if token:
                kw["ContinuationToken"] = token
            page = self._call(f"listing {self.bucket}/{prefix}",
                              self.client.list_objects_v2, **kw)
            for o in page.get("Contents", []) or []:
                out[o["Key"]] = (int(o.get("Size") or 0), o.get("LastModified"))
            if not page.get("IsTruncated"):
                return out
            token = page.get("NextContinuationToken")

    def list_keys(self, prefix: str) -> set:
        return set(self.list_objects(prefix))

    def list_versions(self, prefix: str) -> dict:
        """
        Every version under prefix, hidden copies and delete markers included:
        key -> [{"vid", "size", "latest", "marker", "modified"}, ...].

        Backblaze B2 shows a deleted file as "(hidden)" and Amazon S3 as a
        delete marker; through this API both arrive as delete markers, or as
        a zero-byte version. A bucket without versioning lists each file once,
        with the version id "null".
        """
        out, key_marker, vid_marker = {}, None, None
        while True:
            kw = {"Bucket": self.bucket, "Prefix": prefix, "MaxKeys": 1000}
            if key_marker is not None:
                kw["KeyMarker"] = key_marker
                if vid_marker:
                    kw["VersionIdMarker"] = vid_marker
            page = self._call(f"listing versions in {self.bucket}/{prefix}",
                              self.client.list_object_versions, **kw)
            for kind, marker in (("Versions", False), ("DeleteMarkers", True)):
                for v in page.get(kind, []) or []:
                    out.setdefault(v["Key"], []).append({
                        "vid": v.get("VersionId") or "null",
                        "size": int(v.get("Size") or 0),
                        "latest": bool(v.get("IsLatest")),
                        "marker": marker,
                        "modified": v.get("LastModified"),
                    })
            if not page.get("IsTruncated"):
                return out
            key_marker = page.get("NextKeyMarker")
            vid_marker = page.get("NextVersionIdMarker")

    def put_image(self, key: str, path: Path) -> None:
        extra = {"ContentType": "image/jpeg", "CacheControl": IMAGE_CACHE_CONTROL}
        if self.provider == "aws":
            # Uploads land in Standard explicitly. A lifecycle rule can still
            # move them later, which is what lifecycle_warnings() is for.
            extra["StorageClass"] = "STANDARD"
        with open(path, "rb") as fh:
            self._call(f"uploading {key}", self.client.put_object,
                       Bucket=self.bucket, Key=key, Body=fh.read(), **extra)

    def put_text(self, key: str, text: str) -> None:
        self._call(f"uploading {key}", self.client.put_object, Bucket=self.bucket,
                   Key=key, Body=text.encode("utf-8"),
                   ContentType="text/plain; charset=utf-8", CacheControl="no-store")

    def delete(self, key: str) -> None:
        self._call(f"deleting {key}", self.client.delete_object,
                   Bucket=self.bucket, Key=key)

    def erase_versions(self, pairs: list) -> tuple[list, list]:
        """
        Delete specific versions, a thousand to a request: (key, version id)
        pairs. Naming the version is what makes a delete final - with every
        version of a file gone, nothing is left hidden or waiting for a
        lifecycle rule. Returns (erased, failed) like delete_many.
        """
        erased, failed, one_by_one = [], [], False
        for i in range(0, len(pairs), 1000):
            chunk = pairs[i:i + 1000]
            if not one_by_one:
                try:
                    resp = self.client.delete_objects(
                        Bucket=self.bucket,
                        Delete={"Objects": [{"Key": k, "VersionId": v} for k, v in chunk],
                                "Quiet": True})
                    errs = {(e.get("Key"), e.get("VersionId") or "null"):
                            f"{e.get('Code')}: {e.get('Message', '')}".strip(": ")
                            for e in resp.get("Errors", []) or []}
                    erased += [kv for kv in chunk if kv not in errs]
                    failed += [(f"{k} ({v})", why) for (k, v), why in errs.items()]
                    continue
                except Exception:
                    one_by_one = True
            for k, v in chunk:
                try:
                    self._call(f"erasing {k}", self.client.delete_object,
                               Bucket=self.bucket, Key=k, VersionId=v)
                    erased.append((k, v))
                except S3Error as exc:
                    failed.append((f"{k} ({v})", str(exc)))
        return erased, failed

    def erase(self, key: str) -> None:
        """Erase one file outright, every version of it."""
        try:
            versions = self.list_versions(key).get(key, [])
        except S3Error:
            versions = []
        pairs = [(key, v["vid"]) for v in versions]
        if not pairs:
            self.delete(key)
            return
        _, failed = self.erase_versions(pairs)
        if failed:
            raise S3Error(f"erasing {key} failed - {failed[0][1]}")

    def delete_many(self, keys: list) -> tuple[list, list]:
        """
        Delete keys, a thousand to a request. Returns (deleted, failed), each
        a list of keys; failed pairs each key with why.

        A service that turns the batch request away - some S3-compatible ones
        reject the checksum header current SDKs put on it - gets the same keys
        one request at a time instead.
        """
        deleted, failed, one_by_one = [], [], False
        for i in range(0, len(keys), 1000):
            chunk = keys[i:i + 1000]
            if not one_by_one:
                try:
                    resp = self.client.delete_objects(
                        Bucket=self.bucket,
                        Delete={"Objects": [{"Key": k} for k in chunk], "Quiet": True})
                    errs = {e.get("Key"): f"{e.get('Code')}: {e.get('Message', '')}".strip(": ")
                            for e in resp.get("Errors", []) or []}
                    deleted += [k for k in chunk if k not in errs]
                    failed += [(k, why) for k, why in errs.items()]
                    continue
                except Exception:
                    one_by_one = True
            for k in chunk:
                try:
                    self.delete(k)
                    deleted.append(k)
                except S3Error as exc:
                    failed.append((k, str(exc)))
        return deleted, failed

    # -- the bucket's own rules ---------------------------------------------
    def _rules(self) -> tuple[Optional[list], Optional[str]]:
        """(rules, None), or (None, why they could not be read)."""
        try:
            cfg = self.client.get_bucket_lifecycle_configuration(Bucket=self.bucket)
        except Exception as exc:
            code = (getattr(exc, "response", {}) or {}).get("Error", {}).get("Code", "")
            if code in ("NoSuchLifecycleConfiguration",):
                return [], None
            return None, _client_error(exc)
        return cfg.get("Rules", []) or [], None

    def _applies(self, rule: dict) -> bool:
        """Whether an enabled rule reaches this folder's files."""
        if rule.get("Status") != "Enabled":
            return False
        flt = rule.get("Filter") or {}
        and_ = flt.get("And") or {}
        # A rule limited by tags never touches these files, which carry none.
        if "Tag" in flt or and_.get("Tags"):
            return False
        prefix = flt.get("Prefix", and_.get("Prefix", rule.get("Prefix", ""))) or ""
        mine = object_key(self.folder, "", "") if self.folder else ""
        return mine.startswith(prefix) or prefix.startswith(mine)

    def lifecycle_warnings(self) -> tuple[list[str], Optional[str]]:
        """
        Rules that would break the gallery later: moving its files to an
        archive class, or deleting them after so many days. Returns the
        warnings, and a note when the rules could not be read at all.
        """
        rules, why = self._rules()
        if rules is None:
            return [], f"could not read the bucket's lifecycle rules ({why})"
        out = []
        for r in rules:
            if not self._applies(r):
                continue
            name = r.get("ID") or "unnamed"
            for t in r.get("Transitions", []) or []:
                sc = str(t.get("StorageClass", "")).upper()
                when = (f"after {t['Days']} days" if "Days" in t
                        else f"on {t.get('Date')}" if t.get("Date") else "")
                if sc in _UNREADABLE:
                    out.append(f"rule {name!r} moves files to {sc} {when}: photographs "
                               "stop loading until each one is restored")
                elif sc in _BILLED_PER_VIEW:
                    out.append(f"rule {name!r} moves files to {sc} {when}: every view "
                               "is billed as a retrieval")
                elif sc == "INTELLIGENT_TIERING":
                    out.append(f"rule {name!r} moves files to INTELLIGENT_TIERING {when}: "
                               "fine unless its archive tiers are switched on")
            exp = r.get("Expiration") or {}
            if "Days" in exp or exp.get("Date"):
                when = f"after {exp['Days']} days" if "Days" in exp else f"on {exp.get('Date')}"
                out.append(f"rule {name!r} deletes files {when}: the gallery loses them")
        return out, None

    def behavior(self) -> dict:
        """
        What this bucket does with a plain ("soft") delete:

          versions  "on" - deleted files are kept as hidden or older copies
                    "off" - a delete erases the file there and then
                    "unknown" - versioning could not be read
          days      the lifecycle rule's days until hidden copies are erased,
                    or None when no readable rule erases them
          scope     the folder the rule covers; "" for the whole bucket
          error     why the rules could not be read, when they could not
        """
        rules, why = self._rules()
        if self.provider == "b2":
            versions = "on"                 # every B2 bucket keeps versions
        else:
            try:
                status = self.client.get_bucket_versioning(Bucket=self.bucket).get("Status")
                versions = "on" if status in ("Enabled", "Suspended") else "off"
            except Exception:
                versions = "unknown"
        days, scope = None, ""
        for r in rules or []:
            n = (r.get("NoncurrentVersionExpiration") or {}).get("NoncurrentDays")
            if self._applies(r) and n and (days is None or int(n) < days):
                flt = r.get("Filter") or {}
                days = int(n)
                scope = flt.get("Prefix", (flt.get("And") or {}).get("Prefix", r.get("Prefix", ""))) or ""
        return {"versions": versions, "days": days, "scope": scope, "error": why}

    def versions_note(self) -> Optional[str]:
        """Whether deleted files would linger, still billed, as old versions."""
        rules, _ = self._rules()
        cleans = any(self._applies(r) and r.get("NoncurrentVersionExpiration")
                     for r in (rules or []))
        if cleans:
            return None
        if self.provider == "b2":
            return ("Backblaze keeps every version of a file unless the bucket is set "
                    "to keep only the last one. Without that, files deleted from the "
                    "gallery stay stored and billed. (Bucket Settings -> Lifecycle "
                    "Settings -> Keep only the last version of the file.)")
        try:
            v = self.client.get_bucket_versioning(Bucket=self.bucket)
        except Exception:
            return None
        if v.get("Status") == "Enabled":
            return ("Versioning is on for this bucket and no rule expires old "
                    "versions, so files deleted from the gallery stay stored and billed.")
        return None


# ---------------------------------------------------------------------------
# --s3-delete
# ---------------------------------------------------------------------------

def plan_prune(store: S3Store, folder: str, slug: str, in_use: set, now: float,
               versions: bool = False) -> dict:
    """
    What removing a gallery's unused files would remove, without removing
    anything.

    Only two places are looked at: the gallery's own folder, and the folder
    --s3-check writes its test files to. Another gallery's folder, and
    anything else in the bucket, is never listed, let alone touched.

      orphans   Photo Scout images in the gallery's folder the gallery no
                longer shows: an edited, hidden or dropped photograph's
      strays    anything else in the gallery's folder - not a file this tool
                writes there
      leftovers --s3-check test files over an hour old, from a check that
                did not get to delete its own
      old       (versions=True only) hidden and older copies already in the
                gallery's folder - of files in use, or already deleted - which
                only an erase by version removes

    Every entry is {"key", "size", "versions"}; versions lists the version ids
    an erase removes, and is None when the listing was a plain one. The
    current version of a file the gallery shows is never in any group.
    `total` is how many files the gallery's folder holds now, which the
    half-a-gallery guard compares against.
    """
    gallery = object_key(folder, slug)
    checks = f"{folder}/_check/" if folder else "_check/"
    orphans, strays, leftovers, old = [], [], [], []

    def age(modified) -> Optional[float]:
        return now - modified.timestamp() if hasattr(modified, "timestamp") else None

    if not versions:
        files = store.list_objects(gallery)
        for key, (size, modified) in sorted(files.items()):
            if key in in_use:
                continue
            name = key[len(gallery):]
            entry = {"key": key, "size": size, "versions": None, "modified": modified,
                     "extra": 0}
            (orphans if IMAGE_NAME.fullmatch(name) else strays).append(entry)
        for key, (size, modified) in sorted(store.list_objects(checks).items()):
            a = age(modified)
            if a is None or a > CHECK_LEFTOVER_AGE:
                leftovers.append({"key": key, "size": size, "versions": None,
                                  "modified": modified, "extra": 0})
        return {"gallery": gallery, "total": len(files), "orphans": orphans,
                "strays": strays, "leftovers": leftovers, "old": old, "versions": False}

    files = store.list_versions(gallery)
    total = 0
    for key, entries in sorted(files.items()):
        latest = next((e for e in entries if e["latest"]), None)
        current = latest if latest and not latest["marker"] else None
        total += 1 if current else 0
        if current and key not in in_use:
            name = key[len(gallery):]
            # "extra" counts the hidden and older versions behind it, which an
            # erase removes along with it.
            entry = {"key": key, "size": current["size"],
                     "versions": [e["vid"] for e in entries],
                     "modified": current["modified"], "extra": len(entries) - 1}
            (orphans if IMAGE_NAME.fullmatch(name) else strays).append(entry)
            continue
        # In use, so its current version stays; or already deleted, so every
        # version left is a hidden or older copy.
        for e in entries:
            if e is not current:
                old.append({"key": key, "size": e["size"], "versions": [e["vid"]],
                            "modified": e["modified"], "marker": e["marker"]})
    for key, entries in sorted(store.list_versions(checks).items()):
        latest = next((e for e in entries if e["latest"]), None)
        current = latest if latest and not latest["marker"] else None
        a = age(current["modified"]) if current else None
        if current and a is not None and a <= CHECK_LEFTOVER_AGE:
            continue                        # a check may be using it right now
        if not current:                     # already deleted: hidden copies only
            old.extend({"key": key, "size": e["size"], "versions": [e["vid"]],
                        "modified": e["modified"], "marker": e["marker"]} for e in entries)
            continue
        leftovers.append({"key": key, "size": current["size"],
                          "versions": [e["vid"] for e in entries],
                          "modified": current["modified"], "extra": len(entries) - 1})
    # Each file's copies newest first, as the console lists them.
    old.sort(key=lambda r: (r["key"], -(r["modified"].timestamp()
                                        if hasattr(r.get("modified"), "timestamp") else 0)))
    return {"gallery": gallery, "total": total, "orphans": orphans, "strays": strays,
            "leftovers": leftovers, "old": old, "versions": True}


def prune_guard_tripped(plan: dict) -> bool:
    """More than half the gallery's files would go: likely a mistake."""
    n = len(plan["orphans"]) + len(plan["strays"])
    return plan["total"] > 0 and n * 2 > plan["total"]


def plan_size(plan: dict, old: bool = False) -> tuple[int, int]:
    """(files, bytes) of the unused files - or, with old=True, of the hidden
    and older copies only."""
    every = plan["old"] if old else plan["orphans"] + plan["strays"] + plan["leftovers"]
    return len(every), sum(e["size"] for e in every)


def human_bytes(n: int) -> str:
    if n < 1024:
        return f"{n:.0f} B"
    for unit in ("KB", "MB"):
        n /= 1024
        if n < 1024:
            return f"{n:.1f} {unit}"
    return f"{n / 1024:.1f} GB"


# ---------------------------------------------------------------------------
# --s3-check
# ---------------------------------------------------------------------------

def run_check(store: S3Store, public_base: str, user_agent: str, log) -> int:
    """
    Walk the whole path once, the way a visitor's photograph will travel:
    write a test file to the bucket, fetch it back through the Worker at
    `public_base`, delete it, then read the bucket's rules. Each step says what
    to fix if it fails. Returns a process exit code.
    """
    import secrets
    import urllib.error
    import urllib.request

    log(f"Bucket: {store.describe}")
    failed = False

    try:
        store.list_keys(object_key(store.folder, "", "") if store.folder else "")
        log("  ok    the key can list the folder")
    except S3Error as exc:
        log(f"  FAIL  {exc}")
        log("        Check the bucket name, the endpoint, and that the key may list files.")
        return 2

    name = f"psc-check-{secrets.token_hex(16)}.txt"
    key = f"{store.folder}/_check/{name}" if store.folder else f"_check/{name}"
    body = f"photo-scout check {secrets.token_hex(8)}"
    try:
        store.put_text(key, body)
        log("  ok    the key can upload")
    except S3Error as exc:
        log(f"  FAIL  {exc}")
        log("        The key needs permission to write files in this bucket.")
        return 2

    url = f"{public_base}/_check/{name}"
    try:
        # The address is built from --site and --s3-image-url, not from input.
        req = urllib.request.Request(url, headers={"User-Agent": user_agent})
        with urllib.request.urlopen(req, timeout=30) as resp:  # nosec B310
            got, status = resp.read().decode("utf-8", "replace"), resp.status
    except urllib.error.HTTPError as exc:
        got, status = exc.read(2000).decode("utf-8", "replace"), exc.code
    except (urllib.error.URLError, OSError) as exc:
        got, status = "", f"unreachable ({getattr(exc, 'reason', exc)})"
    if status == 200 and got.strip() == body:
        log(f"  ok    the Worker serves it at {public_base}/")
    else:
        failed = True
        log(f"  FAIL  {url} answered {status}")
        if status == 404 and got.strip() != "Not found":
            log("        Nothing is answering there. Add the Worker route for this path")
            log("        (for example example.com/psc-img/*) - see worker/IMAGES.md.")
        elif status == 404:
            log("        The Worker answered but found no file. Its S3_BUCKET and S3_FOLDER")
            log("        must name the same bucket and folder as --s3-upload.")
        elif status == 502:
            log("        The Worker could not read the bucket. Check its S3_ENDPOINT,")
            log("        S3_KEY_ID and S3_SECRET, and that the key may read files.")
        elif status == 500:
            log("        A Worker setting is missing, or PASS_SECRET is under 32 characters.")
            log("        worker/IMAGES.md lists them.")

    try:
        store.erase(key)
        log("  ok    the key can delete (--s3-delete needs this)")
    except S3Error as exc:
        log(f"  note  {exc}")
        log("        The test file stays behind. --s3-delete will need delete permission.")

    warnings, note = store.lifecycle_warnings()
    for w in warnings:
        log(f"  WARN  {w}")
    if note:
        log(f"  note  {note}; make sure no rule moves this folder to Glacier or")
        log("        another archive class, or deletes files from it")
    if not warnings and not note:
        log("  ok    no lifecycle rule archives or expires these files")
    vn = store.versions_note()
    if vn:
        log(f"  note  {vn}")

    log("Everything checks out." if not failed else "Fix the step marked FAIL and run --s3-check again.")
    return 2 if failed else 0

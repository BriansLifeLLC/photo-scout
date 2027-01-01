#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Brian's Life LLC
# Part of Photo Scout. See the LICENSE file for terms.
"""
photo_scout_galleries.py - which gallery is which, in Ghost and in the bucket.

Used by photo_scout_ghost.py. A page's address (its slug) can be changed in
Ghost, so it cannot say on its own whether a gallery is new, renamed or
deleted. Ghost also gives every page an ID that never changes. This keeps each
gallery's ID beside the upload records, and works the rest out from it.

A gallery whose images are in a bucket also names its bucket folder in the
page itself. That finds galleries published from another computer, and ones
whose ID changed when Ghost was restored.

Nothing here changes Ghost or the bucket.
"""
from __future__ import annotations

import html
import json
import re
import sqlite3
import time
import urllib.parse
from datetime import datetime
from typing import NamedTuple, Optional

import photo_scout_s3 as s3

SCHEMA = """
CREATE TABLE IF NOT EXISTS galleries (
    site         TEXT NOT NULL,          -- host and path, as site_key() gives it
    page_id      TEXT NOT NULL,          -- Ghost's own ID, the same after a rename
    slug         TEXT NOT NULL,
    images       TEXT NOT NULL,          -- 'bucket' | 'ghost'
    dest         TEXT NOT NULL,          -- as in s3_uploads; '' if never in a bucket
    access       TEXT NOT NULL,
    was          TEXT NOT NULL,          -- earlier slugs, separated by spaces
    published_at INTEGER NOT NULL,
    PRIMARY KEY (site, page_id)
);
"""

_LABEL = re.compile(r'data-psc-gallery="([^"]*)"')
_NAME = re.compile(r'data-psc-name="([^"]*)"')
_WAS = re.compile(r'data-psc-was="([^"]*)"')
_DATA = re.compile(r'class="psc-data">(.*?)</script>', re.S)
_IMAGE = re.compile(r"/([a-z0-9][a-z0-9-]*)/(" + s3.IMAGE_NAME.pattern + ")")


def site_key(url: str) -> str:
    p = urllib.parse.urlparse(url)
    return (p.netloc + p.path).lower().rstrip("/")


def folder_of(dest: str) -> str:
    """The gallery's own folder, the last part of a destination."""
    return dest.rsplit("|", 1)[-1]


# ---------------------------------------------------------------------------
# Reading a page
# ---------------------------------------------------------------------------

def card(page: dict) -> str:
    """The gallery's markup in a page, or '' if Photo Scout did not make it."""
    found = []

    def walk(node):
        if isinstance(node, dict):
            if isinstance(node.get("html"), str):
                found.append(node["html"])
            for child in node.get("children") or []:
                walk(child)
    try:
        walk(json.loads(page.get("lexical") or "{}").get("root"))
    except (ValueError, AttributeError, TypeError):
        pass
    return next((h for h in found if 'class="psc-wrap' in h), "")


def label(markup: str, what: re.Pattern = _LABEL) -> str:
    """The bucket folder a gallery names in its page, or ''."""
    m = what.search(markup)
    name = html.unescape(m.group(1)) if m else ""
    return name if s3.SLUG_RE.fullmatch(name) else ""


def earlier_slugs(markup: str) -> list[str]:
    m = _WAS.search(markup)
    return [w for w in (m.group(1).split() if m else []) if s3.SLUG_RE.fullmatch(w)]


def photo_count(markup: str) -> Optional[int]:
    m = _DATA.search(markup)
    try:
        return len(json.loads(m.group(1).replace("<\\/", "</"))["p"])
    except (AttributeError, ValueError, KeyError, TypeError):
        return None


def nice_date(when, clock: bool = False) -> str:
    """'December 27, 2026' from a timestamp or Ghost's ISO text, in local time."""
    try:
        d = (datetime.fromtimestamp(when) if isinstance(when, (int, float))
             else datetime.fromisoformat(str(when).replace("Z", "+00:00")).astimezone())
    except (ValueError, OSError, OverflowError):
        return ""
    text = f"{d.strftime('%B')} {d.day}, {d.year}"
    if clock:
        text += f", {d.hour % 12 or 12}:{d.minute:02d} {'am' if d.hour < 12 else 'pm'}"
    return text


# ---------------------------------------------------------------------------
# The records
# ---------------------------------------------------------------------------

class Records:
    """The galleries table, in the same file as the upload records."""

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        conn.executescript(SCHEMA)

    def all(self, site: Optional[str] = None) -> list:
        return self.conn.execute(
            "SELECT * FROM galleries WHERE ? IS NULL OR site = ? ORDER BY published_at DESC",
            (site, site)).fetchall()

    def by_slug(self, site: str, slug: str):
        return next((r for r in self.all(site) if r["slug"] == slug), None)

    def by_page(self, site: str, page_id: str):
        return next((r for r in self.all(site) if r["page_id"] == page_id), None)

    def save(self, site: str, page: dict, *, images: str, dest: str = "", access: str = "",
             was=(), when: Optional[float] = None) -> None:
        """Keep a gallery as it now stands. Anything not given stays as it was recorded."""
        old = self.by_page(site, page["id"])
        slugs = (old["was"].split() if old else []) + ([old["slug"]] if old else []) + list(was)
        kept = [s for s in dict.fromkeys(slugs) if s != page["slug"]]
        # An address belongs to one page, so any other record of it is out of date.
        self.conn.execute("DELETE FROM galleries WHERE site = ? AND slug = ? AND page_id <> ?",
                          (site, page["slug"], page["id"]))
        self.conn.execute(
            "INSERT OR REPLACE INTO galleries VALUES (?,?,?,?,?,?,?,?)",
            (site, page["id"], page["slug"], images, dest or (old["dest"] if old else ""),
             access or page.get("visibility") or (old["access"] if old else "public"),
             " ".join(kept), int(when if when is not None else time.time())))
        self.conn.commit()

    def moved(self, record, page: dict) -> None:
        """The same gallery, now at another address or under another ID."""
        self.save(record["site"], page, images=record["images"], dest=record["dest"],
                  was=[*record["was"].split(), record["slug"]], when=record["published_at"])
        if record["page_id"] != page["id"]:
            self.forget(record)

    def forget(self, record) -> None:
        self.conn.execute("DELETE FROM galleries WHERE site = ? AND page_id = ?",
                          (record["site"], record["page_id"]))
        self.conn.commit()

    def uploads(self) -> dict:
        """Every bucket folder uploaded to from here: dest -> (files, last upload)."""
        return {r[0]: (r[1], r[2]) for r in self.conn.execute(
            "SELECT dest, COUNT(*), MAX(uploaded_at) FROM s3_uploads GROUP BY dest")}

    def forget_uploads(self, dest: str) -> None:
        self.conn.execute("DELETE FROM s3_uploads WHERE dest = ?", (dest,))
        self.conn.commit()


# ---------------------------------------------------------------------------
# Searching the site
# ---------------------------------------------------------------------------

class Item(NamedTuple):
    """What is worth keeping of a page or post."""
    kind: str                   # 'page' | 'post'
    page: dict                  # id, slug, status and visibility
    made: bool                  # carries a Photo Scout gallery
    folder: str                 # the bucket folder it names, or ''
    was: list
    files: set                  # (folder, file name) of every bucket image in it


class Search:
    """Every page and post on the site, read once, when first needed."""

    def __init__(self, client):
        self.client, self._items = client, None

    @property
    def items(self) -> list[Item]:
        if self._items is None:
            self._items = []
            for kind in ("page", "post"):
                for p in self.client.browse_all(kind + "s"):
                    markup = card(p)
                    self._items.append(Item(
                        kind, {k: p.get(k) for k in ("id", "slug", "status", "visibility",
                                                     "updated_at")},
                        bool(markup), label(markup), earlier_slugs(markup),
                        set(_IMAGE.findall(json.dumps(p)))))
        return self._items

    def galleries(self, folder: str) -> list[Item]:
        """The galleries that name this bucket folder as theirs."""
        return [i for i in self.items if folder and i.folder == folder]

    def using(self, folder: str) -> list[Item]:
        """Anything that shows an image from this bucket folder."""
        return [i for i in self.items
                if i.folder == folder or any(f == folder for f, _ in i.files)]


# ---------------------------------------------------------------------------
# What is at a slug
# ---------------------------------------------------------------------------

class Found(NamedTuple):
    """
    here      a page has this slug
    renamed   none does, but a gallery that used to is at another slug
    unclear   none does, and more than one gallery could be it
    deleted   none does, and the gallery that did is gone
    new       nothing is known of it
    """
    kind: str
    page: Optional[dict] = None
    record: Optional[sqlite3.Row] = None
    others: tuple = ()


def locate(client, records: Records, search: Search, site: str, slug: str,
           on_s3: bool) -> Found:
    page = client.find_page(slug)
    if page:
        return Found("here", page, records.by_page(site, page.get("id")))
    record = records.by_slug(site, slug)
    if record:
        page = client.get_page(record["page_id"])
        if page and card(page):
            return Found("renamed", page, record)
    uploaded = any(folder_of(d) == slug for d in records.uploads())
    folder = folder_of(record["dest"]) if record else (slug if on_s3 or uploaded else "")
    if folder:
        hits = [i for i in search.galleries(folder) if i.kind == "page"]
        if len(hits) > 1:
            return Found("unclear", None, record, tuple(i.page["slug"] for i in hits))
        page = client.get_page(hits[0].page["id"]) if hits else None
        if page:
            return Found("renamed", page, record or records.by_page(site, page["id"]))
    return Found("deleted" if record or uploaded else "new", None, record)


def pick_folder(client, records: Records, search: Search, site: str, slug: str,
                page: Optional[dict], record, place: str) -> str:
    """
    The bucket folder for a gallery. It keeps the one it has, whatever its slug
    is now. A new one is named after the slug, or slug-2 and so on if another
    gallery has that. place is the destination up to the folder.
    """
    mine = page["id"] if page else None
    has = (label(card(page)) if page else "") or (folder_of(record["dest"]) if record else "")
    if has and page:
        # A page duplicated in Ghost names the folder of the one it was copied from.
        owner = next((r for r in records.all(site)
                      if r["dest"] == place + has and r["page_id"] != mine), None)
        own = records.by_page(site, mine)
        if not owner or (own and own["dest"] == place + has):
            return has
        other = client.get_page(owner["page_id"])
        if not other or label(card(other)) != has:
            return has
        has = ""
    base, n = has or slug, 1
    name = base
    while any(i.page["id"] != mine for i in search.galleries(name)):
        n += 1
        name = f"{base[:180].rstrip('-')}-{n}"
    return name


def pick_name(records: Records, site: str, slug: str, page: Optional[dict], record,
              folder: str, beside: bool) -> str:
    """
    What visitors' tags are kept under: a name the gallery keeps for good. It is
    the bucket folder, or for images in Ghost the slug it began with. beside means
    a renamed gallery, which has that name already, is being kept.
    """
    markup = card(page) if page else ""
    named = label(markup)
    # A page duplicated in Ghost has just been given a folder of its own.
    if not (folder and named and folder != named):
        has = label(markup, _NAME) or named
        if has:
            return has
    if folder:
        return folder
    mine = {page["id"] if page else None, record["page_id"] if record else None}
    taken = {w for r in records.all(site) if r["page_id"] not in mine for w in r["was"].split()}
    if beside:
        taken.add(slug)
    name, n = slug, 1
    while name in taken:
        n += 1
        name = f"{slug}-{n}"
    return name


# ---------------------------------------------------------------------------
# Deleted galleries whose images are still in the bucket
# ---------------------------------------------------------------------------

def left_behind(client, records: Records, store, site: str, place: str, current: str,
                log) -> list[tuple]:
    """
    (folder, files, bytes) for each gallery recorded in this bucket whose page
    is gone from Ghost. current is the page just published. Records are put
    right along the way: a new address or ID, or a folder that is gone too.
    """
    search, gone = None, []
    for r in records.all(site):
        if r["page_id"] == current or r["images"] != "bucket" or not r["dest"].startswith(place):
            continue
        page = client.get_page(r["page_id"])
        if page:
            if page["slug"] != r["slug"]:
                records.moved(r, page)
            continue
        folder = folder_of(r["dest"])
        search = search or Search(client)
        hits = search.galleries(folder)
        if len(hits) == 1 and hits[0].kind == "page":
            if hits[0].page["id"] == current:
                records.forget(r)
            else:
                records.moved(r, hits[0].page)
                log(f"NOTE: /{hits[0].page['slug']}/ has a new page ID in Ghost, perhaps after a "
                    "restore. Records updated.")
            continue
        if search.using(folder):
            continue
        files = store.list_objects(s3.object_key(store.folder, folder))
        if files:
            gone.append((folder, len(files), sum(size for size, _ in files.values())))
        else:
            records.forget(r)
            records.forget_uploads(r["dest"])
            log(f"Cleared from the records: {folder} (no page, no files left)")
    return gone


# ---------------------------------------------------------------------------
# --list-galleries
# ---------------------------------------------------------------------------

def bucket_folders(store) -> dict:
    """Every gallery folder under the store's own: name -> {file name: size}."""
    top = f"{store.folder}/" if store.folder else ""
    found: dict[str, dict] = {}
    for key, (size, _) in store.list_objects(top).items():
        name, _, file = key[len(top):].partition("/")
        if file and s3.SLUG_RE.fullmatch(name):
            found.setdefault(name, {})[file] = size
    # A bucket may hold other things. Only a folder with our images in it is ours.
    return {n: f for n, f in found.items() if any(s3.IMAGE_NAME.fullmatch(x) for x in f)}


def print_table(log, head: list, rows: list) -> None:
    widths = [max(len(str(r[i])) for r in [head, *rows]) for i in range(len(head))]
    for r in [head, *rows]:
        log("  " + "  ".join(f"{str(v):<{w}}" for v, w in zip(r, widths)).rstrip())


def run_list(records: Records, log, site: Optional[str] = None,
             search: Optional[Search] = None, store=None, place: str = "", ask=None) -> int:
    """
    The galleries published from here. With a site, each one's page and whether
    it is still there; with a bucket, what is in it now and what is unused.

    One with neither a page nor a file left is cleared from the records. Ghost
    cannot say whether it still has a deleted gallery's images, so for those
    ask(question) decides, and without it they stay listed.
    """
    rows: dict[str, dict] = {}                  # dest, or a page ID for images in Ghost
    for dest, (files, last) in records.uploads().items():
        if dest.startswith(place):
            rows[dest] = {"record": None, "files": files, "last": last}
    inside = bucket_folders(store) if store else None
    for name in inside or ():
        rows.setdefault(place + name, {"record": None, "files": 0, "last": 0})
    for r in records.all(site):
        if r["dest"] and r["dest"].startswith(place) and (r["images"] == "bucket"
                                                          or r["dest"] in rows):
            row = rows.setdefault(r["dest"], {"record": None, "files": 0, "last": 0})
            if not row["record"] or r["images"] == "bucket":
                row["record"] = r
            row["last"] = max(row["last"], r["published_at"])

    notes, deleted, cleared, unused_live, places = [], [], [], False, {}
    for dest, row in sorted(rows.items(), key=lambda kv: (kv[0].rsplit("|", 1)[0], -kv[1]["last"])):
        folder, rec = folder_of(dest), row["record"]
        files = inside.get(folder, {}) if inside is not None else None
        where, status, used = (f"/{rec['slug']}/" if rec else "?"), "not checked", set()
        live, moved_off = True, False
        if search:
            hits = search.galleries(folder)
            pages = [i for i in hits if i.kind == "page"]
            known = records.by_page(site, pages[0].page["id"]) if len(pages) == 1 else None
            elsewhere = known and known["dest"] and known["dest"] != dest
            now_in_ghost = rec and rec["images"] == "ghost" and any(
                i.page["id"] == rec["page_id"] for i in search.items)
            if elsewhere:
                where, status = f"/{pages[0].page['slug']}/", "now in another bucket or folder"
                moved_off = True
            elif len(hits) == 1 and pages:
                page = pages[0].page
                where = f"/{page['slug']}/"
                status = page["status"] or "?"
                # slug-2 is the folder of a gallery that was new, not renamed.
                if page["slug"] != folder and not (rec and rec["slug"] == page["slug"]
                                                   and not rec["was"]):
                    status += ", renamed"
                if rec and rec["page_id"] != page["id"]:
                    records.moved(rec, page)
                    notes.append(f"NOTE: {where} has a new page ID in Ghost, perhaps after a "
                                 "restore. Records updated.")
                elif rec and rec["slug"] != page["slug"]:
                    records.moved(rec, page)
                elif not rec and sum(folder_of(d) == folder for d in rows) == 1:
                    records.save(site, page, images="bucket", dest=dest,
                                 was=[*pages[0].was, folder], when=row["last"] or None)
            elif hits:
                where = " ".join(f"/{i.page['slug']}/" for i in hits)
                status = f"shared by {len(hits)}"
            elif search.using(folder):
                where, status = "none", "no gallery, but images in use"
            elif now_in_ghost:
                status, moved_off = "images now in Ghost", True
            else:
                live = False
                where, status = "none", "page deleted" if rec else "no page found"
            if not elsewhere:
                used = {n for i in search.using(folder) for f, n in i.files if f == folder}
        line = [folder, where, status]
        if files is None:
            line += [f"{row['files']:,}"]
        else:
            if not files and not live:
                # Neither a page nor a file is left, so there is nothing to keep.
                if rec and rec["images"] == "bucket":
                    records.forget(rec)
                records.forget_uploads(dest)
                cleared.append(folder)
                continue
            if not files and moved_off:
                records.forget_uploads(dest)
                continue
            extra = [n for n in files if n not in used]
            line += [f"{len(files):,}", s3.human_bytes(sum(files.values()))]
            line += [("all" if len(extra) == len(files) and files else f"{len(extra):,}")
                     if search else "?"]
            unused_live |= bool(search and live and extra and not moved_off)
        if not live or moved_off:
            deleted.append(folder)
        line.append(nice_date(row["last"]) if row["last"] else "not from here")
        places.setdefault(dest.rsplit("|", 1)[0], []).append(line)

    in_ghost, no_page = [], []
    if search or not place:
        listed = set()
        for r in records.all(site):
            if r["images"] != "ghost":
                continue
            item = next((i for i in search.items if i.page["id"] == r["page_id"]
                         or (i.made and i.kind == "page" and i.page["slug"] == r["slug"])),
                        None) if search else None
            if item:
                listed.add(item.page["id"])
                if (item.page["id"], item.page["slug"]) != (r["page_id"], r["slug"]):
                    records.moved(r, item.page)
            if search and not item:
                no_page.append(r)
            status = (item.page["status"] if item else "page deleted") if search else "not checked"
            in_ghost.append([f"/{item.page['slug'] if item else r['slug']}/", status,
                             nice_date(r["published_at"]) if r["published_at"] else "?"])
        for i in (search.items if search else []):
            if i.made and i.kind == "page" and not i.folder and i.page["id"] not in listed:
                records.save(site, i.page, images="ghost", when=0)
                in_ghost.append([f"/{i.page['slug']}/", i.page["status"], "?"])

    if not places and not in_ghost and not cleared:
        log("No galleries found.")
        return 0
    for key, lines in places.items():
        host, bucket, top = (key.split("|") + ["", ""])[:3]
        log(f"Bucket {bucket}" + (f", folder {top}" if top else "") + f" ({host})")
        head = ["Folder", "Page", "Status"]
        head += ["Files", "Size", "Unused"] if inside is not None else ["Files uploaded"]
        print_table(log, [*head, "Last published"], lines)
    if in_ghost:
        log("Images stored in Ghost")
        print_table(log, ["Page", "Status", "Last published"], in_ghost)
    for n in notes:
        log(n)
    if not search:
        log("Add --site, with GHOST_ADMIN_KEY set, to check each page.")
    if inside is None:
        if places:
            log("Files are counted from this computer's records. Add --s3-upload to see what is "
                "in the bucket now.")
    else:
        log("Sizes are of current files. Older versions the bucket keeps are not counted.")
    if deleted:
        log("No page uses these folders: " + ", ".join(deleted))
        log("  Check Ghost first. To remove one, delete only that folder in your bucket's console,")
        log("  not the bucket.")
    if unused_live:
        log("To remove unused files from a gallery that is still there, publish it again with")
        log("--s3-delete soft.")
    if cleared:
        log(f"Cleared from the records: {', '.join(cleared)} (no page, no files left)")
    if no_page:
        log("Images from deleted galleries may still be in Ghost: --ghost-cleanup list finds them.")
        if ask and ask(f"Stop listing {', '.join(r['slug'] for r in no_page)}?"):
            for r in no_page:
                records.forget(r)
            log("Cleared from the records.")
    return 0

#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Brian's Life LLC
# Part of Photo Scout. See the LICENSE file for terms.
"""
photo_scout_ghost_cleanup.py - clearing unused gallery images out of Ghost.

Used by photo_scout_ghost.py --ghost-cleanup. Ghost's Admin API can upload
images but has no way to list or delete them, so the files can only be
removed on the server itself. This works out which of the images Photo Scout
uploaded are still used by a post or page, and writes a script to run on a
self-hosted Ghost (the Docker install) that moves the rest out of Ghost's
content folder into a quarantine folder beside it. Nothing is ever deleted:
the quarantine folder holds a restore script, and emptying it is left to you.

What counts as in use is decided fresh every time, from what the site's posts
and pages reference right now - drafts and scheduled ones included - so a
gallery can move between Ghost's storage and a bucket and back again.
"""
from __future__ import annotations

import concurrent.futures
import json
import re
import sqlite3
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Optional

SCRIPT_NAME = "ghost-quarantine.sh"

# A path Photo Scout's upload can have inside Ghost's images folder, reduced to
# the part every copy of it shares: 2026/08/psc-<16 hex>-t, or -t-1 when Ghost
# renamed a second upload of the same name. Resized copies under size/w600/
# and the _o original Ghost keeps when it shrinks an upload reduce to it too.
_UPLOAD = re.compile(r"(\d{4}/\d{2}/psc-[0-9a-f]{16}-[tp](?:-\d+)?)(?:_o)?\.(?:jpe?g|png|webp|avif)",
                     re.IGNORECASE)

EXPLAIN = """\
--ghost-cleanup clears gallery images that Photo Scout uploaded to Ghost and
no post or page uses anymore - for example after a gallery moved to a bucket
with --s3-upload. Ghost's API cannot delete images, so this works on a
self-hosted Ghost installed with Docker, through a script you run on the
server. It does not work on Ghost(Pro), which gives no access to the files.
Choose an option:

  --ghost-cleanup list     Show which uploaded images are unused, and write
                           ghost-quarantine.sh to the photo_scout output folder.
                           Run that on the server: it moves the unused images out
                           of Ghost's content folder into a new folder where you
                           run it, with a restore script beside them. Changes
                           nothing itself.
  --ghost-cleanup forget   After the script has run: check the moved images are
                           gone from the site, then remove them from the upload
                           record, so a later publish uploads them again if a
                           gallery needs them on Ghost.

Both need --site; list also needs the Admin API key."""


def canonical(path: str) -> Optional[str]:
    """The shared part of an uploaded image's path, or None if it is not one of ours."""
    m = _UPLOAD.search(path or "")
    return m.group(1).lower() if m else None


def references(posts: list, pages: list) -> dict:
    """
    Every uploaded image any post or page points at, mapped to the titles of
    what points at it. The whole of each one is searched - its content in
    every format, its feature and social images - so nothing that shows an
    image is missed.
    """
    used: dict[str, set] = {}
    for item in list(posts) + list(pages):
        text = json.dumps(item, ensure_ascii=False)
        title = item.get("title") or item.get("slug") or "(untitled)"
        for m in _UPLOAD.finditer(text):
            used.setdefault(m.group(1).lower(), set()).add(title)
    return used


def uploads_on_record(manifest_path: Path) -> list:
    """Photo Scout's record of its uploads to Ghost, read-only; [] if there is none."""
    if not manifest_path.exists():
        return []
    uri = f"file:{urllib.parse.quote(str(manifest_path))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT photo_id, kind, url_path, filename FROM uploads ORDER BY url_path")]
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()


def _safe_comment(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9 .:/_-]", "", text)[:200]


def write_script(path: Path, keep: set, site: str) -> None:
    """The quarantine script, with the images still in use written into it."""
    keep_lines = "\n".join(sorted(keep))
    body = (_SCRIPT.replace("__SITE__", _safe_comment(site))
            .replace("__WRITTEN__", time.strftime("%Y-%m-%d %H:%M"))
            .replace("__EPOCH__", str(int(time.time()) + 1))
            .replace("__KEEP__", keep_lines))
    path.write_text(body, encoding="utf-8", newline="\n")


def run_list(client, site: str, manifest_path: Path, out_dir: Path,
             log: Callable[[str], None]) -> int:
    """--ghost-cleanup list."""
    posts, pages = client.browse_all("posts"), client.browse_all("pages")
    if not posts and not pages:
        log("ERROR: Ghost returned no posts or pages at all, so there is no telling "
            "which images are in use.")
        log("       Nothing was written. Check --site, --admin-url and the key.")
        return 1
    used = references(posts, pages)
    record = uploads_on_record(manifest_path)
    by_canon: dict[str, dict] = {}
    for r in record:
        c = canonical(r["url_path"])
        if c:
            by_canon[c] = r
    unused = sorted(c for c in by_canon if c not in used)
    in_use = sorted(c for c in by_canon if c in used)

    log(f"Ghost cleanup: {site} - {len(posts)} post(s) and {len(pages)} page(s) read")
    if record:
        log(f"  {len(by_canon)} image(s) uploaded to Ghost from this computer are on "
            f"record: {len(in_use)} in use, {len(unused)} not used by any post or page")
    else:
        log(f"  No upload record at {manifest_path} - nothing uploaded from this "
            "computer is on record.")
    counts: dict[str, int] = {}
    for c in in_use:
        for title in used[c]:
            counts[title] = counts.get(title, 0) + 1
    others = sum(1 for c in used if c not in by_canon)
    if counts or others:
        log("  In use by:")
        for title, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
            log(f"      {title} ({n})")
        if others:
            log(f"      and {others} more not on this computer's record - uploaded "
                "elsewhere, or an older copy")
    if unused:
        log(f"  Not used ({len(unused)}):")
        for c in unused:
            log(f"      {by_canon[c]['url_path']}")
    log("  The script also finds, by name, uploads that are not on this record -")
    log("  older copies of edited photographs, or uploads from another computer -")
    log("  and leaves anything a post or page uses where it is.")

    script = out_dir / SCRIPT_NAME
    out_dir.mkdir(parents=True, exist_ok=True)
    write_script(script, set(used), site)
    log("")
    log(f"Wrote {script}")
    log("To use it:")
    log("  1. Copy it to the server that runs Ghost, e.g.")
    log(f"       scp \"{script}\" you@your-server:")
    log("  2. On the server, from the folder the quarantine folder should go in:")
    log(f"       sh {SCRIPT_NAME} --list     every file it would move")
    log(f"       sh {SCRIPT_NAME}            move them, after asking")
    log("     It says so if it needs sudo to reach Docker or Ghost's files.")
    log("  3. Then, here:  --ghost-cleanup forget")
    log("The script reads Ghost's posts as they are now: write it again if they "
        "change before you run it.")
    return 0


def _status(url: str, user_agent: str, timeout: int) -> Optional[int]:
    req = urllib.request.Request(url, method="HEAD")
    req.add_header("User-Agent", user_agent)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except (urllib.error.URLError, OSError, ValueError):
        return None


def run_forget(site: str, manifest_path: Path, user_agent: str,
               log: Callable[[str], None], timeout: int = 30) -> int:
    """--ghost-cleanup forget."""
    record = uploads_on_record(manifest_path)
    if not record:
        log(f"Ghost cleanup: no uploads to Ghost on record at {manifest_path} - "
            "nothing to forget.")
        return 0
    base = site.rstrip("/")
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(lambda r: _status(base + r["url_path"], user_agent, timeout),
                              record))
    gone = [r for r, c in zip(record, codes) if c in (404, 410)]
    there = sum(1 for c in codes if c is not None and 200 <= c < 400)
    unsure = len(record) - len(gone) - there
    if gone:
        conn = sqlite3.connect(manifest_path)
        with conn:
            conn.executemany("DELETE FROM uploads WHERE photo_id = ? AND kind = ?",
                             [(r["photo_id"], r["kind"]) for r in gone])
        conn.close()
    log(f"Ghost cleanup: checked {len(record)} image(s) on record against {base}")
    log(f"  {len(gone)} gone from the site - removed from the upload record"
        + (", so a gallery that needs them on Ghost uploads them again" if gone else ""))
    log(f"  {there} still there - in use, or not moved yet")
    if unsure:
        log(f"  {unsure} could not be checked - kept on record; run forget again later")
    if there:
        log("  If you moved images that still show here, your CDN may be serving cached")
        log("  copies: purge its cache, then run forget again.")
    return 0


# The script run on the server. POSIX sh, so it needs nothing beyond what
# every Linux server running Docker already has.
_SCRIPT = r"""#!/bin/sh
# Photo Scout - move gallery images Ghost no longer uses out of its content folder.
#
# Written by photo_scout_ghost.py --ghost-cleanup list on __WRITTEN__
# for __SITE__.
#
# Run it on the server that runs Ghost (the Docker install), from the folder
# the quarantine folder should be created in:
#
#   sh ghost-quarantine.sh --list    show every file it would move
#   sh ghost-quarantine.sh           move them, after asking
#   sh ghost-quarantine.sh -y        move them without asking
#
# It finds Ghost's content folder by asking Docker; --content DIR names it
# instead. Only images Photo Scout uploaded are candidates. Any that a post or
# page used when this was written stay where they are, and so does anything
# uploaded since. Nothing is deleted: the files move into a new folder,
# psc-quarantine-<date>, in the current folder, beside a restore.sh that puts
# them back. No existing folder or file is ever written into or over.
#
# Run it as a user who can use Docker and change Ghost's content folder. If
# yours can't, it stops before moving anything and says to use sudo.

set -u
LIST=0
YES=0
CONTENT=""

die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
    case "$1" in
        --list) LIST=1 ;;
        -y|--yes) YES=1 ;;
        --content) shift; [ $# -gt 0 ] || die "--content needs a folder."; CONTENT=$1 ;;
        -h|--help) sed -n '2,/^$/p' "$0"; exit 0 ;;
        *) die "unknown option $1 (--list, -y or --content DIR)" ;;
    esac
    shift
done

if [ -z "$CONTENT" ]; then
    command -v docker >/dev/null 2>&1 || die "docker is not available here. Run this on the server that runs Ghost, or name its content folder with --content DIR."
    IDS=$(docker ps --filter label=com.docker.compose.service=ghost --format '{{.ID}}' 2>/dev/null) \
        || die "could not ask Docker about its containers. Try again with sudo."
    if [ -z "$IDS" ]; then
        IDS=$(docker ps --format '{{.ID}} {{.Image}}' 2>/dev/null \
              | awk '$2 ~ /(^|\/)ghost(:|@|$)/ {print $1}')
    fi
    [ -n "$IDS" ] || die "no running Ghost container found. Start Ghost, or name its content folder with --content DIR."
    [ "$(printf '%s\n' "$IDS" | wc -l)" -eq 1 ] || die "more than one Ghost container is running. Name the content folder of the one to clean with --content DIR."
    CONTENT=$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/ghost/content"}}{{.Source}}{{end}}{{end}}' "$IDS" 2>/dev/null)
    [ -n "$CONTENT" ] || die "the Ghost container keeps its content inside itself, not in a folder on this server, so there is nothing here to move."
fi
[ -d "$CONTENT/images" ] || die "$CONTENT has no images folder - is it Ghost's content folder?"
CONTENT=$(cd "$CONTENT" && pwd -P) || die "cannot open $CONTENT."
HERE=$(pwd -P)
case "$HERE/" in
    "$CONTENT"/*) die "this folder is inside Ghost's content folder. Run it from somewhere else, such as the folder Ghost is installed in." ;;
esac

# A folder, followed to where it really is, must still be inside Ghost's content
# folder: a link planted in there cannot send a move anywhere else.
inside() {
    d=$(cd "$1" 2>/dev/null && pwd -P) || return 1
    case "$d/" in "$CONTENT"/*) return 0 ;; esac
    return 1
}

WORK=$(mktemp -d) || die "cannot make a temporary folder."
trap 'rm -rf "$WORK"' EXIT INT TERM
# Anything uploaded after this script was written is left alone: the posts
# that may use it were not read.
touch -d "@__EPOCH__" "$WORK/written" 2>/dev/null || die "this needs touch -d, from GNU coreutils."
cat > "$WORK/keep" <<'KEEP_EOF'
__KEEP__
KEEP_EOF

# Every file named like a Photo Scout upload - the image, the _o original
# Ghost keeps when it shrinks one, and its resized copies under size/ - then
# reduced to the part all copies share, so a used image keeps all of them.
( cd "$CONTENT" && find images -type f -name 'psc-*' ! -path 'images/activitypub/*' ! -newer "$WORK/written" ) \
    | grep -E '/psc-[0-9a-fA-F]{16}-[tpTP](-[0-9]+)?(_o)?\.[A-Za-z0-9]+$' \
    | LC_ALL=C sort > "$WORK/found"
sed -E 's#^images/##; s#^size/[^/]+/(format/[^/]+/)?##; s#(_o)?\.[A-Za-z0-9]+$##' "$WORK/found" \
    | tr 'A-Z' 'a-z' > "$WORK/canon"
paste "$WORK/found" "$WORK/canon" \
    | awk -F '\t' -v keep="$WORK/keep" 'BEGIN { while ((getline k < keep) > 0) used[k] = 1 }
                                         !($2 in used) { print $1 }' > "$WORK/move"

N=$(grep -c . "$WORK/move")
if [ "$N" -eq 0 ]; then
    echo "Nothing to move: every Photo Scout image in $CONTENT/images is in use."
    exit 0
fi
KB=$(cd "$CONTENT" && tr '\n' '\0' < "$WORK/move" | xargs -0 du -ck | tail -n 1 | cut -f 1)
SIZE=$(awk -v k="$KB" 'BEGIN { if (k >= 1048576) printf "%.1f GB", k / 1048576;
                               else if (k >= 1024) printf "%.1f MB", k / 1024;
                               else printf "%d KB", k }')

if [ "$LIST" -eq 1 ]; then
    sed 's#^#    #' "$WORK/move"
    echo "$N file(s), $SIZE, would move out of $CONTENT."
    exit 0
fi

# A folder of its own every time: never one that already exists.
Q="psc-quarantine-$(date +%Y-%m-%d)"
if [ -e "$HERE/$Q" ]; then
    i=2
    while [ -e "$HERE/$Q-$i" ]; do i=$((i + 1)); done
    Q="$Q-$i"
fi
[ -w "$HERE" ] || die "cannot create a folder in $HERE. Run it with sudo, or from a folder you can write to."
while IFS= read -r f; do
    inside "$CONTENT/$(dirname "$f")" || die "$f is reached through a link that leads outside Ghost's content folder. Nothing was moved."
    [ -w "$CONTENT/$(dirname "$f")" ] || die "moving Ghost's files needs permission to change its content folder, which belongs to the container's user. Run it with sudo: sudo sh $0"
done < "$WORK/move"
if [ "$(df -P "$HERE" | awk 'NR == 2 { print $1 }')" != "$(df -P "$CONTENT" | awk 'NR == 2 { print $1 }')" ]; then
    FREE=$(df -Pk "$HERE" | awk 'NR == 2 { print $4 }')
    [ "$FREE" -gt $((KB + 1024)) ] || die "$HERE is on another disk with too little free space for $SIZE."
fi

sed -n '1,20p' "$WORK/move" | sed 's#^#    #'
[ "$N" -gt 20 ] && echo "    ... and $((N - 20)) more - --list shows them all"
echo "This will create the folder $Q in $HERE"
echo "and move $N file(s) ($SIZE) out of Ghost's content folder ($CONTENT) into it."
echo "They will disappear from your site; restore.sh in that folder puts them back."
if [ "$YES" -eq 1 ]; then
    echo "Continue? yes (-y)"
elif [ -t 0 ]; then
    printf 'Continue? [y/N] '
    read -r ANSWER || ANSWER=""
    case "$ANSWER" in
        y|Y|yes|YES|Yes) ;;
        *) echo "Nothing was moved."; exit 0 ;;
    esac
else
    echo "Continue? no - nobody here to answer. Add -y to answer in advance."
    exit 1
fi

umask 077        # the quarantine folder is readable by its owner only
mkdir "$HERE/$Q" || die "could not create $HERE/$Q, or it appeared in the meantime. Nothing was moved."
set -C          # from here on, no file is written over another
printf '%s\n' "$CONTENT" > "$HERE/$Q/content-folder.txt"
: > "$HERE/$Q/files.txt"
MOVED=0
FAILED=0
while IFS= read -r f; do
    mkdir -p "$HERE/$Q/$(dirname "$f")" \
        && mv -n -- "$CONTENT/$f" "$HERE/$Q/$f" && [ -e "$HERE/$Q/$f" ] && [ ! -e "$CONTENT/$f" ] \
        && { printf '%s\n' "$f" >> "$HERE/$Q/files.txt"; MOVED=$((MOVED + 1)); } \
        || { echo "Could not move $f"; FAILED=$((FAILED + 1)); }
done < "$WORK/move"

cat > "$HERE/$Q/restore.sh" <<'RESTORE_EOF'
#!/bin/sh
# Photo Scout - put the files in this folder back into Ghost's content folder,
# where ghost-quarantine.sh moved them from. A file Ghost has again in the
# meantime is left alone.
#
#   sh restore.sh       after asking
#   sh restore.sh -y    without asking
#   --content DIR       Ghost's content folder, if it has moved since
set -u
die() { printf 'ERROR: %s\n' "$*" >&2; exit 1; }
inside() {
    d=$(cd "$1" 2>/dev/null && pwd -P) || return 1
    case "$d/" in "$CONTENT"/*) return 0 ;; esac
    return 1
}
Q=$(cd "$(dirname "$0")" && pwd -P)
YES=0
CONTENT=$(cat "$Q/content-folder.txt" 2>/dev/null)
while [ $# -gt 0 ]; do
    case "$1" in
        -y|--yes) YES=1 ;;
        --content) shift; [ $# -gt 0 ] || die "--content needs a folder."; CONTENT=$1 ;;
        *) die "unknown option $1 (-y or --content DIR)" ;;
    esac
    shift
done
[ -d "$CONTENT/images" ] || die "$CONTENT is not Ghost's content folder. Name it with --content DIR."
CONTENT=$(cd "$CONTENT" && pwd -P) || die "cannot open $CONTENT."
N=$(grep -c . "$Q/files.txt")
echo "This will move $N file(s) from $Q back into Ghost's content folder ($CONTENT)."
if [ "$YES" -eq 1 ]; then
    echo "Continue? yes (-y)"
elif [ -t 0 ]; then
    printf 'Continue? [y/N] '
    read -r ANSWER || ANSWER=""
    case "$ANSWER" in y|Y|yes|YES|Yes) ;; *) echo "Nothing was moved."; exit 0 ;; esac
else
    echo "Continue? no - nobody here to answer. Add -y to answer in advance."
    exit 1
fi
BACK=0
KEPT=0
MISSING=0
while IFS= read -r f; do
    # Only what ghost-quarantine.sh writes here: a path under images/, with no
    # way out of either folder.
    case "$f" in
        images/*) ;;
        *) echo "Skipped $f - not a path this folder's files can have"; continue ;;
    esac
    case "$f" in
        */../*|*/..|*/./*) echo "Skipped $f - not a path this folder's files can have"; continue ;;
    esac
    if [ ! -e "$Q/$f" ]; then MISSING=$((MISSING + 1))
    elif [ -e "$CONTENT/$f" ] || [ -L "$CONTENT/$f" ]; then KEPT=$((KEPT + 1))
    elif mkdir -p "$CONTENT/$(dirname "$f")" && inside "$CONTENT/$(dirname "$f")" \
            && mv -n -- "$Q/$f" "$CONTENT/$f"; then BACK=$((BACK + 1))
    else echo "Could not put back $f"
    fi
done < "$Q/files.txt"
echo "Put back $BACK file(s)."
[ "$KEPT" -gt 0 ] && echo "$KEPT were not, because Ghost already has a file there."
[ "$MISSING" -gt 0 ] && echo "$MISSING were no longer in this folder."
echo "If you ran --ghost-cleanup forget since moving them, the next publish to Ghost"
echo "uploads those photographs again rather than reusing these. Nothing breaks."
RESTORE_EOF

echo "Moved $MOVED file(s) into $HERE/$Q."
[ "$FAILED" -gt 0 ] && echo "$FAILED could not be moved, and are still in Ghost's content folder."
echo "Ghost no longer serves them. If anything on the site looks wrong:"
echo "    sh $HERE/$Q/restore.sh"
echo "When you are sure, deleting that folder removes them for good:"
echo "    rm -r $HERE/$Q"
echo "Then, where you publish from:  photo_scout_ghost.py ... --ghost-cleanup forget"
"""

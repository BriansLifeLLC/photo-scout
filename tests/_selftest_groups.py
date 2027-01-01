"""
Which look-alikes count as near-duplicates.

The hash sees the broad pattern of light and nothing else, so it finds many
pairs that are not the same photograph. Chaining them once put 413 photographs
from a dozen shoots behind one. These are the rules that keep a group honest.
"""
import contextlib
import io

from _shared import check, finish                 # noqa: E402
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("groups")
import photo_scout as ps                          # noqa: E402


def bits(n):
    """A hash n bits away from zero."""
    return (1 << n) - 1


def grouped(*photos):
    """Groups for (name, hash, folder, taken) rows, given best score first."""
    db = SCRATCH / "scores.sqlite3"
    db.unlink(missing_ok=True)
    c = ps.Cache(db)
    for i, (name, h, folder, taken) in enumerate(photos):
        c.conn.execute("INSERT INTO photos (path, rel_path, folder, filename, phash, composite, "
                       "taken_at) VALUES (?,?,?,?,?,?,?)",
                       (name, name, folder, name, f"{h:016x}", 90 - i, taken))
    c.commit()
    with contextlib.redirect_stdout(io.StringIO()):
        ps.run_dedup(c)
    out = {}
    for r in c.all_rows():
        out.setdefault(r["dup_of"] or r["path"], []).append(r["path"])
    c.close()
    return sorted("".join(g) for g in out.values())


NOON, SOON, LATER = "2011-06-28 12:00:00", "2011-06-28 12:09:00", "2011-06-28 12:30:00"
A, B = "2011-06-28 - Wyoming", "2010-03-12 - Arches"
for label, photos, want in (
    ("five bits apart in one shoot", [("a", 0, A, NOON), ("b", bits(5), A, LATER)], ["ab"]),
    ("a subfolder is the same shoot", [("a", 0, A, NOON), ("b", bits(5), A + "/Publish", None)], ["ab"]),
    ("a chain: c matches b but not a, half an hour on",
     [("a", 0, A, NOON), ("b", bits(5), A, NOON), ("c", bits(8), A, LATER)], ["ab", "c"]),
    ("the same chain within ten minutes",
     [("a", 0, A, NOON), ("b", bits(5), A, NOON), ("c", bits(8), A, SOON)], ["abc"]),
    ("but not past eight bits", [("a", 0, A, NOON), ("b", bits(5), A, NOON), ("c", bits(9), A, SOON)],
     ["ab", "c"]),
    ("nor without a date", [("a", 0, A, None), ("b", bits(5), A, None), ("c", bits(8), A, None)],
     ["ab", "c"]),
    ("alike, from different shoots", [("a", 0, A, NOON), ("b", bits(2), B, LATER)], ["a", "b"]),
    ("identical hashes, different shoots and times", [("a", 0, A, NOON), ("b", 0, B, LATER)], ["a", "b"]),
    ("an edited copy filed elsewhere", [("a", 0, A, NOON), ("b", bits(5), B, NOON)], ["ab"]),
    ("a copy with its date stripped", [("a", 0, A, NOON), ("b", 0, B, None)], ["ab"]),
    ("that and edited", [("a", 0, A, NOON), ("b", bits(1), B, None)], ["a", "b"]),
    ("a half-written date is no date", [("a", 0, A, "2011-06-28"), ("b", bits(1), B, "2011-06-28")],
     ["a", "b"]),
    ("the leftovers of a chain group among themselves",
     [("a", 0, A, NOON), ("b", bits(5), A, NOON), ("c", bits(10), A, LATER), ("d", bits(12), A, LATER)],
     ["ab", "cd"]),
):
    got = grouped(*photos)
    check(f"{label}: {' '.join(want)}", got == want, "" if got == want else str(got))

finish()

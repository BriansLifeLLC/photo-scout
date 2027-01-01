"""
Several photographs at a time, and one run at a time.

Checked here: that any number of workers gives the same results in the same
order as one, for photographs, clips, files that are broken and files that are
too small; that the models are never used by two threads at once; that no more
than a few photographs wait in memory; that Ctrl+C keeps what was scored; that a
second run on the same output folder is turned away, while one on another is
not; and that two runs can fetch the same model at once.
"""
import contextlib
import functools
import hashlib
import http.server
import io
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from _shared import ROOT, Bench, check, finish, save_photo, scorer  # noqa: E402
from _scratch import scratch                                        # noqa: E402
SCRATCH = scratch("parallel")
import photo_scout as ps                                            # noqa: E402

busy, overlaps_seen, threads = threading.Lock(), [], set()


class Watched(scorer(lambda n: 4 + n % 7 * 0.3, lambda n: 3.5 + n % 5 * 0.4)):
    """Scores by turn, so that a different order would give different scores."""
    stop_after = None

    def score(self, img, detail=None):
        if not busy.acquire(blocking=False):
            overlaps_seen.append(1)
        try:
            threads.add(threading.get_ident())
            if self.stop_after and self.n >= self.stop_after:
                raise KeyboardInterrupt
            return super().score(img, detail)
        finally:
            if busy.locked():
                busy.release()


bench = Bench(SCRATCH / "one", ["A"] * 20 + ["B"] * 20, Watched)
LIB = bench.lib
rng = np.random.default_rng(3)
save_photo(rng, LIB / "A" / "SMALL.JPG", (300, 200))
(LIB / "B" / "BROKEN.JPG").write_bytes(b"not a photograph")
FFMPEG = ps.have_ffmpeg()
if FFMPEG:
    for i, secs in enumerate((9, 2, 7)):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"testsrc=size=1280x720:rate=12:duration={secs}", "-pix_fmt", "yuv420p",
                        str(LIB / "B" / f"CLIP_{i}.MP4")], check=True)
    (LIB / "B" / "CLIP_9.MP4").write_bytes(b"not a clip")
else:
    print("SKIP  clips, because ffmpeg is not on PATH")


def scout(out, *a, lib=LIB):
    buf = io.StringIO()
    with bench._in_place(), contextlib.redirect_stdout(buf):
        rc = ps.main(["--root", str(lib), "--out", str(out), "--no-calibrate", *a])
    return rc, buf.getvalue()


def rows(out):
    with contextlib.closing(sqlite3.connect(out / "scores.sqlite3")) as conn:
        conn.row_factory = sqlite3.Row
        return [{k: r[k] for k in r.keys() if k not in ("scored_at", "extracted_path")}
                for r in conn.execute("SELECT * FROM photos ORDER BY rowid")]


def made(out):
    return {str(p.relative_to(out)): hashlib.sha256(p.read_bytes()).hexdigest()
            for d in ("thumbs", "previews", "extracted_stills") for p in (out / d).rglob("*") if p.is_file()}


print("=== the same results ===")
rc, log = scout(SCRATCH / "w1", "--workers", "1")
want, files = rows(SCRATCH / "w1"), made(SCRATCH / "w1")
check("one at a time", rc == 0 and "Preparing 1 photograph at a time" in log
      and sum(r["error"] is None for r in want) >= 40, log[-900:])
check("the broken file has its error, and the small one is left out",
      [r["filename"] for r in want if r["error"] and r["source_type"] == "photo"] == ["BROKEN.JPG"]
      and not any("SMALL" in r["path"] for r in want))
for n in (2, 8):
    rc, log = scout(SCRATCH / f"w{n}", "--workers", str(n))
    check(f"{n} at a time: every result the same, in the same order", rc == 0 and rows(SCRATCH / f"w{n}") == want
          and f"Preparing {n} photographs at a time" in log, log[-900:])
    check("and every thumbnail, preview and still", made(SCRATCH / f"w{n}") == files)
check("the models were used from one thread, one image at a time", len(threads) == 1 and not overlaps_seen)
check("the frames sampled from clips are cleared away", not (SCRATCH / "w8" / "_frame_tmp").exists())
check("the summary has both halves", "Waiting for photos" in log and "for each of 8 workers" in log
      and "all 8 added together" in log
      and "Blur and exposure" in log, log[-1800:])
rc, log = scout(SCRATCH / "w0", "--workers", "0")
check("0 is refused", rc == 2 and "1 or more" in log and not (SCRATCH / "w0").exists())
check("by default there is at least one, and no more than the limit",
      all(1 <= ps.default_workers(d) <= ps.MAX_WORKERS for d in (None, "cuda", "cpu"))
      and ps.default_workers("cpu") <= 2)

print("\n=== only a few ahead ===")
started, done, most = [0], [0], [0]


def job():
    started[0] += 1
    most[0] = max(most[0], started[0] - done[0])


with ThreadPoolExecutor(4) as pool:
    for f in ps.in_order(pool, (job for _ in range(200)), 6):
        f.result()
        time.sleep(0.001)
        done[0] += 1
check("no more than that wait for the models", started[0] == 200 and most[0] <= 7, str(most))
with ThreadPoolExecutor(4) as pool:
    got = [f.result() for f in ps.in_order(pool, [functools.partial(
        lambda i: time.sleep(0.02 if i % 4 == 0 else 0) or i, i) for i in range(40)], 9)]
check("slow ones do not lose their place", got == list(range(40)))

print("\n=== Ctrl+C ===")
Watched.stop_after = 30
out = SCRATCH / "stopped"
try:
    scout(out, "--workers", "4", "--no-video")
    check("it stops", False)
except KeyboardInterrupt:
    check("it stops", True)
Watched.stop_after = None
kept = len(rows(out))
good = sum(r["error"] is None for r in rows(out))           # a broken file is tried again
check("with what was saved", 25 <= kept <= 31, str(kept))
rc, log = scout(out, "--workers", "4", "--no-video")
check("and the next run does the rest", rc == 0 and f"{good} already scored" in log
      and {r["path"] for r in rows(out)} == {r["path"] for r in want if r["source_type"] == "photo"}, log[:900])

print("\n=== one run for each output folder ===")
HOLD = """
import sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import photo_scout as ps
with ps.only_run(Path(sys.argv[2])):
    print("held", flush=True)
    time.sleep(60)
"""
before = rows(out)
other = subprocess.Popen([sys.executable, "-c", HOLD, str(ROOT), str(out)], stdout=subprocess.PIPE, text=True)
check("(another program has it)", other.stdout.readline().strip() == "held")
for a in ((), ("--report-only",), ("--rescore",), ("--reset", "--yes")):
    rc, log = scout(out, *a)
    check(f"{a[0] if a else 'a plain run'} is turned away, changing nothing", rc == 2
          and "another run of Photo Scout is using" in log and "--out" in log and rows(out) == before, log)
rc, log = scout(SCRATCH / "w2", "--report-only")
check("another output folder is free", rc == 0, log[-300:])
other.kill()
other.wait()
other.stdout.close()
rc, log = scout(out, "--report-only")
check("a run that was killed leaves nothing locked", rc == 0, log[-300:])
rc, log = scout(out, "--reset", "--yes", "--no-video")
check("--reset works under the lock, and does not mention it", rc == 0 and ps.LOCK_FILE not in log, log[:900])

print("\n=== two runs fetching the same model ===")
BODY = os.urandom(300_000)
SHA = hashlib.sha256(BODY).hexdigest()


class Slow(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        for i in range(0, len(BODY), 30_000):
            self.wfile.write(BODY[i:i + 30_000])
            time.sleep(0.01)

    def log_message(self, *a): pass


web = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Slow)
threading.Thread(target=web.serve_forever, daemon=True).start()
models = SCRATCH / "models"
models.mkdir()
stale, fresh = models / "m.pth.1-a.part", models / "m.pth.2-b.part"
for f in (stale, fresh):
    f.write_bytes(b"x")
os.utime(stale, (1_600_000_000, 1_600_000_000))
schemes, ps.DOWNLOAD_SCHEMES = ps.DOWNLOAD_SCHEMES, ("http", "https")
try:
    with ThreadPoolExecutor(4) as pool:
        for f in [pool.submit(ps.download_verified, f"http://127.0.0.1:{web.server_port}/m", models / "m.pth",
                              SHA, 10 ** 6) for _ in range(4)]:
            f.result()
    ok = True
except Exception as exc:
    ok = repr(exc)
ps.DOWNLOAD_SCHEMES = schemes
web.shutdown()
check("all succeed, and the file is whole", ok is True and (models / "m.pth").read_bytes() == BODY, str(ok))
check("an old partial file is cleared, and another run's is left", {p.name for p in models.iterdir()}
      == {"m.pth", fresh.name}, str(list(models.iterdir())))

finish()

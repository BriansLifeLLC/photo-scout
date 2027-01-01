"""
Tagging verification: Python-side sanitizing and loading, the payload baked into
the report, CSV export, --reset preservation, and the presence/consistency of the
browser-side machinery (colors, chips, dropdown, filtering). Then the report is
used in a real browser, the way a person would.
"""
import csv, io, contextlib, json, os, re, shutil, sqlite3
from pathlib import Path
import numpy as np

from _shared import check, finish, save_photo, scorer# noqa: E402
import _tools                                     # noqa: E402
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("tags")
import photo_scout as ps

LIB = SCRATCH / "tag_lib"; OUT = SCRATCH / "tag_out"
for d in (LIB, OUT):
    shutil.rmtree(d, ignore_errors=True)
LIB.mkdir(parents=True)
rng = np.random.default_rng(90)
d = LIB / "2011 Wyoming"; d.mkdir()
for i in range(6):
    save_photo(rng, d / f"DSC_{i:04d}.JPG")

ps.Scorer = scorer(lambda n: 5.0 + n * 0.1, 5.0, subject=90.0)
ps.DEFAULT_OUT_DIR = OUT


def run(*a):
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        rc = ps.main(["--root", str(LIB)] + list(a))
    return rc, buf.getvalue()

print("=== sanitize_tag ===")
cases = [
    ("Lake Photos", "Lake Photos", "multi-word kept"),
    ("  Lake   Photos  ", "Lake Photos", "whitespace collapsed and trimmed"),
    ("snow-capped_peak2", "snow-capped_peak2", "hyphen, underscore, digits kept"),
    ("Lake!@#$%^&*()Photos", "LakePhotos", "punctuation stripped"),
    ("<script>alert(1)</script>", "scriptalert1script", "angle brackets and quotes gone"),
    ('say "hi"', "say hi", "quotes gone"),
    ("../../etc/passwd", "etcpasswd", "path characters gone"),
    ("Tag\nWith\tControl", "Tag With Control", "newlines and tabs become spaces"),
    ("!!!", "", "punctuation-only rejected"),
    ("   ", "", "whitespace-only rejected"),
    ("---", "", "delimiter-only rejected"),
    ("x" * 80, "x" * 40, "capped at 40"),
    ("|pipe|", "pipe", "pipe stripped (it is the internal delimiter)"),
    (None, "", "non-string rejected"),
    (12345, "", "number rejected"),
]
for raw, want, why in cases:
    got = ps.sanitize_tag(raw)
    check(f"{why}", got == want, f"{raw!r} -> {got!r} (want {want!r})")

print("\n=== load_tags ===")
OUT.mkdir(parents=True, exist_ok=True)
(OUT / "tags.json").write_text(json.dumps({
    str(d / "DSC_0000.JPG"): ["Lake Photos", "Sunset", "lake photos", "  ", "b@d!"],
    str(d / "DSC_0001.JPG"): ["Desert"],
    str(d / "DSC_0002.JPG"): [],
    "bad-value": "not a list",
    "another": 42,
}), encoding="utf-8")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    tags = ps.load_tags(OUT)
check("valid entries loaded", len(tags) == 2, str(sorted(Path(k).name for k in tags)))
check("case-insensitive dedupe keeps first spelling",
      tags[str(d / "DSC_0000.JPG")] == ["Lake Photos", "Sunset", "bd"],
      str(tags[str(d / "DSC_0000.JPG")]))
check("empty tag list dropped", str(d / "DSC_0002.JPG") not in tags)
check("non-list values dropped", "bad-value" not in tags and "another" not in tags)
check("malformed entries reported", "ignored" in buf.getvalue())

(OUT / "tags.json").write_text("{ this is not json", encoding="utf-8")
buf = io.StringIO()
with contextlib.redirect_stdout(buf):
    broken = ps.load_tags(OUT)
check("corrupt file ignored, not fatal", broken == {})
check("corrupt file left on disk", (OUT / "tags.json").exists())
check("corruption explained", "Could not read" in buf.getvalue())

(OUT / "tags.json").write_text('["a list, not an object"]', encoding="utf-8")
with contextlib.redirect_stdout(io.StringIO()):
    check("non-object json ignored", ps.load_tags(OUT) == {})

print("\n=== tags reach the CSV files, not the page ===")
real_tags = {
    str(d / "DSC_0000.JPG"): ["Quokka One", "Zanzibar"],
    str(d / "DSC_0001.JPG"): ["Okapi", "Quokka One"],
}
(OUT / "tags.json").write_text(json.dumps(real_tags), encoding="utf-8")
rc, log = run()
check("run succeeded with tags present", rc == 0)
check("load reported", "Loaded 4 tags across 2 images" in log, "")
h = (OUT / "report.html").read_text(encoding="utf-8")

check("the page starts with no tags of its own", "const TAGS = {};" in h)
check("no tag from tags.json is in the page",
      not any(t in h for ts in real_tags.values() for t in ts))
with open(OUT / "report.csv", encoding="utf-8-sig", newline="") as fh:
    in_csv = {r["path"]: r["tags"] for r in csv.DictReader(fh) if r["tags"]}
check("the CSV has them", in_csv == {k: "; ".join(v) for k, v in real_tags.items()}, str(in_csv))
check("placeholders replaced", "__STORAGE_KEY__" not in h)
sk = re.search(r"const STORE_KEY = '([^']+)'", h)
check("storage key present and scoped", bool(sk) and sk.group(1).startswith("photo_scout_tags_"),
      sk.group(1) if sk else "")

print("\n=== per-card markup ===")
check("every card has a tag key", h.count("data-tagkey=") == 6, str(h.count("data-tagkey=")))
check("every card has a tag input", h.count('class="taginput"') == 6)
check("comma/Enter hinted in the placeholder", "add tag, comma or Enter" in h)
check("tag keys are the database paths",
      all(str(d / f"DSC_{i:04d}.JPG").replace("\\", "&#92;") in h or
          str(d / f"DSC_{i:04d}.JPG") in h for i in range(6)))

print("\n=== browser-side machinery is present and consistent ===")
for frag, why in [
    ("function cleanTag", "sanitizer mirrored in JS"),
    ("[^A-Za-z0-9 _-]", "same character rule as Python"),
    ("function tagHue", "deterministic color"),
    ("137.508", "golden-angle hue spacing"),
    ("function paintTag", "color applied to chips"),
    ("createTextNode(name)", "tags rendered as text, never innerHTML"),
    ("localStorage.setItem(STORE_KEY", "persisted to localStorage"),
    ("beforeunload", "warns about unsaved tags"),
    ("id=\"tagmenu\"", "dropdown container"),
    ("function openMenu", "live typeahead"),
    ("ArrowDown", "keyboard navigation"),
    ("selectTag(menuItems[menuIdx])", "Enter selects the highlighted tag"),
    ("localeCompare", "alphabetical ordering"),
    ("remove from search", "chips are removable"),
    ("a.download = 'tags.json'", "export button"),
]:
    check(why, frag in h)

check("chip filter is exact via the pipe delimiter",
      "selected.map(t => '|' + t.toLowerCase() + '|')" in h)
check("selected tags are ORed, not ANDed",
      "for (const t of chips) if (cardTags.includes(t)) { ok = true; break; }" in h)
check("no leftover AND logic", "okT = false" not in h)
check("card tag data is pipe-delimited",
      "TAGBLOB[key] = '|' + t.join('|').toLowerCase() + '|'" in h)
# Tags are read from TAGBLOB, not from the card, so a photograph whose card is
# still in the template filters on its tags exactly like one on screen.
check("the tag blob is keyed off the payload, not the DOM",
      "const cardTags = TAGBLOB[F_KEY[i]] || '';" in h)
# Every filter narrows the one before it. Written as a chain of `ok &&` rather
# than one boolean line, so a photograph that has already failed is not tested
# against the rest - which is what keeps a pass over the whole library cheap.
check("tag filter joins the other filters",
      all(frag in h for frag in ("if (ok && !showDups)",
                                 "if (ok && kindFilter !== 'all')",
                                 "if (ok && chips.length)",
                                 "if (ok && query)")))
check("free text also searches tags", "cardTags.includes(query)" in h)
check("no stray control characters in the report",
      not any(ord(c) < 9 or 13 < ord(c) < 32 for c in h))

print("\n=== the JS and Python sanitizers agree (executed, not assumed) ===")
import subprocess
if _tools.have("node"):
    fn = re.search(r"( function cleanTag\(raw\) \{.*?\n \})", h, re.S)
    hue = re.search(r"( function tagHue\(name\) \{.*?\n \})", h, re.S)
    check("cleanTag extracted from the report", fn is not None)
    check("tagHue extracted from the report", hue is not None)
    corpus = [
        "Lake Photos", "  Lake   Photos  ", "snow-capped_peak2",
        "Lake!@#$%^&*()Photos", "<script>alert(1)</script>", 'say "hi"',
        "../../etc/passwd", "Tag\nWith\tControl", "!!!", "   ", "---",
        "x" * 80, "|pipe|", "a,b", "Mount   Timpanogos", "-leading", "trailing-",
        "_under_", "MiXeD CaSe", "123", "e" * 39 + "!!", "tab\there",
        "multi\n\nline\n\ntag", "  -_- ", "Zion & Bryce", "50%_grade",
    ]
    js = (fn.group(1) if fn else "") + "\n" + (hue.group(1) if hue else "") + """
const TAG_MAX = 40;
const inp = JSON.parse(process.argv[1]);
console.log(JSON.stringify({
  clean: inp.map(cleanTag),
  hues:  inp.map(cleanTag).filter(Boolean).map(tagHue)
}));
"""
    (SCRATCH / "_tagjs.js").write_text("const TAG_MAX = 40;\n" + (fn.group(1) if fn else "")
                                      + "\n" + (hue.group(1) if hue else "") + """
const inp = JSON.parse(process.argv[2]);
console.log(JSON.stringify({clean: inp.map(cleanTag),
                            hues: inp.map(cleanTag).filter(Boolean).map(tagHue)}));
""", encoding="utf-8")
    out = subprocess.run(["node", str(SCRATCH / "_tagjs.js"), json.dumps(corpus)],
                         capture_output=True, encoding="utf-8")
    if out.returncode != 0:
        check("node ran the extracted JS", False, out.stderr[:200])
    else:
        res = json.loads(out.stdout)
        pyc = [ps.sanitize_tag(c) for c in corpus]
        mismatches = [(c, a, b) for c, a, b in zip(corpus, pyc, res["clean"]) if a != b]
        check("JS cleanTag matches Python sanitize_tag on every input",
              not mismatches, str(mismatches[:3]))
        check("newline case now separates words",
              ps.sanitize_tag("Tag\nWith\tControl") == "Tag With Control",
              ps.sanitize_tag("Tag\nWith\tControl"))
        check("JS never emits a disallowed character",
              all(re.fullmatch(r"[A-Za-z0-9 _-]*", t) for t in res["clean"]))
        check("JS never emits a pipe", all("|" not in t for t in res["clean"]))
        check("JS respects the length cap", all(len(t) <= 40 for t in res["clean"]))
        hues = res["hues"]
        check("hues are in range", all(0 <= x < 360 for x in hues), str(sorted(set(hues))[:6]))
        distinct = len(set(hues)) / max(len(set(t for t in res["clean"] if t)), 1)
        check("distinct tags get distinct hues", distinct > 0.85, f"{distinct:.0%} unique")
        # determinism: same input twice must give the same hue
        out2 = subprocess.run(["node", str(SCRATCH / "_tagjs.js"), json.dumps(corpus)],
                              capture_output=True, encoding="utf-8")
        check("hues are deterministic across runs",
              json.loads(out2.stdout)["hues"] == hues)

print("\n=== CSV export ===")
with open(OUT / "report.csv", encoding="utf-8-sig") as fh:
    rows = list(csv.DictReader(fh))
check("csv has a tags column", "tags" in rows[0])
by_name = {r["filename"]: r for r in rows}
check("tags exported for the right image",
      by_name["DSC_0000.JPG"]["tags"] == "Quokka One; Zanzibar",
      by_name["DSC_0000.JPG"]["tags"])
check("untagged images have an empty cell", by_name["DSC_0005.JPG"]["tags"] == "")

print("\n=== --reset preserves tags ===")
before = (OUT / "tags.json").read_text(encoding="utf-8")
rc, log = run("--reset", "--yes")
check("reset succeeded", rc == 0)
check("reset warned that tags are preserved", "will be PRESERVED" in log)
check("tags.json still exists", (OUT / "tags.json").exists())
check("tags.json byte-identical", (OUT / "tags.json").read_text(encoding="utf-8") == before)
check("derived output really was deleted and rebuilt",
      "Deleted." in log and (OUT / "scores.sqlite3").exists())
h2 = (OUT / "report.html").read_text(encoding="utf-8")
check("the rebuilt page has no tags of its own", "const TAGS = {};" in h2)
with open(OUT / "report.csv", encoding="utf-8-sig", newline="") as fh:
    again = {r["path"]: r["tags"] for r in csv.DictReader(fh) if r["tags"]}
check("and the rebuilt CSV has them again", again == in_csv, str(again))

print("\n=== a reset that cannot finish never costs the tags ===")
# The way Windows refuses to delete a file that another program has open, staged
# so that it happens on every system.
def locked(*a, **k):
    raise PermissionError(13, "The process cannot access the file")

real_replace, real_rmtree = ps.os.replace, shutil.rmtree
everything = sorted(p.relative_to(OUT) for p in OUT.rglob("*"))
ps.os.replace = locked
try:
    rc, log = run("--reset", "--yes")
finally:
    ps.os.replace = real_replace
check("a file in use: refused, saying so, with nothing deleted",
      rc == 1 and "nothing was deleted" in log
      and sorted(p.relative_to(OUT) for p in OUT.rglob("*")) == everything, log[-300:])
shutil.rmtree = locked
try:
    rc, log = run("--reset", "--yes")
finally:
    shutil.rmtree = real_rmtree
check("a folder in use: it says the reset is incomplete, and the tags are untouched",
      rc == 1 and "incomplete" in log
      and (OUT / "tags.json").read_text(encoding="utf-8") == before, log[-300:])
check("the database is still there, so the reset can be run again",
      (OUT / "scores.sqlite3").exists())
written = (OUT / "tags.json").stat().st_mtime_ns
rc, log = run("--reset", "--yes")
check("and run again, it finishes, never having rewritten the tags",
      rc == 0 and "Deleted." in log and (OUT / "tags.json").stat().st_mtime_ns == written
      and (OUT / "tags.json").read_text(encoding="utf-8") == before, log[-300:])
with open(OUT / "report.csv", encoding="utf-8-sig"):          # as Excel would
    rc, log = run("--reset", "--yes")
check("report.csv open elsewhere: Windows refuses and deletes nothing, elsewhere it resets",
      (rc == 1 and "nothing was deleted" in log) if os.name == "nt" else rc == 0, log[-300:])
holder = sqlite3.connect(OUT / "scores.sqlite3")
holder.execute("SELECT COUNT(*) FROM photos").fetchone()
try:
    rc, log = run("--reset", "--yes")
finally:
    holder.close()
check("a database really held open: Windows refuses and keeps it, elsewhere it resets",
      (rc == 1 and "nothing was deleted" in log) if os.name == "nt" else rc == 0, log[-300:])
check("with the tags there either way",
      (OUT / "tags.json").read_text(encoding="utf-8") == before)

print("\n=== no tags at all is fine ===")
(OUT / "tags.json").unlink()
rc, log = run("--report-only")
h3 = (OUT / "report.html").read_text(encoding="utf-8")
check("report builds with no tag file", rc == 0)
check("empty payload emitted", "const TAGS = {};" in h3)
check("tag inputs still rendered", h3.count('class="taginput"') == 6)

# ---------------------------------------------------------------------------
# The same in a real browser. Static string checks can't tell whether typing a
# comma creates a tag, whether the dropdown filters, or whether selecting a
# chip hides the right cards.
# ---------------------------------------------------------------------------
LIB = SCRATCH / "tagb_lib"; OUT = SCRATCH / "tagb_out"
for d in (LIB, OUT):
    shutil.rmtree(d, ignore_errors=True)
LIB.mkdir(parents=True)
rng = np.random.default_rng(4242)
for folder, n in {"2011 Wyoming": 4, "2010 Arches": 3}.items():
    d = LIB / folder; d.mkdir(parents=True)
    for i in range(n):
        save_photo(rng, d / f"DSC_{i:04d}.JPG", (700, 500))

ps.Scorer = scorer(lambda n: 5.0 + n * 0.12, 5.0, subject=90.0)
ps.DEFAULT_OUT_DIR = OUT

# A tags.json beside the report must not put tags on the page: they are the
# browser's own.
OUT.mkdir(parents=True, exist_ok=True)
(OUT / "tags.json").write_text(json.dumps(
    {str(LIB / "2010 Arches" / "DSC_0000.JPG"): ["Desert"]}), encoding="utf-8")
with contextlib.redirect_stdout(io.StringIO()):
    ps.main(["--root", str(LIB)])

REPORT = OUT / "report.html"


sync_playwright = _tools.browser()
with sync_playwright() as pw:
    browser = pw.chromium.launch()
    page = browser.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    page.goto(REPORT.as_uri())
    # The report opens on the folder index, where no card has been built. This
    # suite is about tagging cards, so it works in All photos; tagging inside a
    # folder is covered by the folder suite.
    page.wait_for_selector("#views button[data-view='all']")
    page.click("#views button[data-view='all']")
    page.wait_for_selector(".card")

    def visible():
        return page.eval_on_selector_all(
            ".card", "els => els.filter(e => !e.classList.contains('hidden')).length")
    def chips_of(card_idx):
        return page.eval_on_selector_all(
            f".card:nth-of-type({card_idx}) .tag",
            "els => els.map(e => e.firstChild.textContent)")

    total = page.eval_on_selector_all(".card", "e => e.length")
    print(f"       {total} cards loaded")

    print("=== tags.json does not put tags on the page ===")
    check("no card starts with a tag",
          page.eval_on_selector_all(".card .tag", "e => e.length") == 0)

    print("\n=== typing a tag: Enter commits ===")
    first = page.locator(".card").first
    first.locator(".taginput").click()
    first.locator(".taginput").type("Lake Photos")
    first.locator(".taginput").press("Enter")
    page.wait_for_timeout(120)
    check("multi-word tag created", chips_of(1) == ["Lake Photos"], str(chips_of(1)))
    check("input cleared after commit",
          first.locator(".taginput").input_value() == "")

    print("\n=== comma commits too ===")
    first.locator(".taginput").type("Sunset,")
    page.wait_for_timeout(120)
    check("comma created a second tag", chips_of(1) == ["Lake Photos", "Sunset"], str(chips_of(1)))

    print("\n=== dangerous characters are stripped in the browser ===")
    first.locator(".taginput").type('<img src=x onerror=alert(1)>')
    first.locator(".taginput").press("Enter")
    page.wait_for_timeout(120)
    now = chips_of(1)
    check("no tag contains a bracket or quote",
          all(not any(ch in t for ch in '<>"\'&') for t in now), str(now))
    check("sanitized remnant kept as plain text",
          any("img" in t for t in now), str(now))
    check("no script executed", not errors, str(errors[:2]))
    check("page has no injected img element",
          page.eval_on_selector_all(".tag img", "e => e.length") == 0)

    print("\n=== punctuation-only input is rejected ===")
    before = len(chips_of(1))
    first.locator(".taginput").type("!!!@@@")
    first.locator(".taginput").press("Enter")
    page.wait_for_timeout(120)
    check("no empty tag created", len(chips_of(1)) == before, str(chips_of(1)))

    print("\n=== duplicates are ignored ===")
    first.locator(".taginput").type("lake photos")
    first.locator(".taginput").press("Enter")
    page.wait_for_timeout(120)
    check("case-insensitive duplicate rejected",
          sum(1 for t in chips_of(1) if t.lower() == "lake photos") == 1, str(chips_of(1)))

    print("\n=== colors are unique per tag and stable ===")
    colors = page.eval_on_selector_all(".card .tag", """els => els.map(e => ({
        name: e.firstChild.textContent,
        bg: getComputedStyle(e).backgroundColor}))""")
    by_name = {}
    for c in colors:
        by_name.setdefault(c["name"], set()).add(c["bg"])
    check("each tag has exactly one color",
          all(len(v) == 1 for v in by_name.values()),
          str({k: v for k, v in by_name.items() if len(v) > 1}))
    distinct = {list(v)[0] for v in by_name.values()}
    check("different tags have different colors",
          len(distinct) == len(by_name), f"{len(distinct)} colors for {len(by_name)} tags")
    check("colors are actually applied (not the default)",
          all("rgb" in list(v)[0] for v in by_name.values()))

    print("\n=== tag on a second card, then search ===")
    second = page.locator(".card").nth(1)
    second.locator(".taginput").click()
    second.locator(".taginput").type("Lake Photos,")
    page.wait_for_timeout(120)
    check("same tag on two cards",
          page.eval_on_selector_all(".card .tag",
              "els => els.filter(e => e.firstChild.textContent === 'Lake Photos').length") == 2)

    print("\n=== live typeahead dropdown ===")
    page.click("#q")
    page.wait_for_timeout(100)
    check("menu opens on focus", page.is_visible("#tagmenu"))
    page.fill("#q", "lak")
    page.wait_for_timeout(150)
    opts = page.eval_on_selector_all("#tagmenu div .tag", "e => e.map(x => x.firstChild.textContent)")
    check("typing filters the dropdown live", opts == ["Lake Photos"], str(opts))
    counts = page.eval_on_selector_all("#tagmenu .count", "e => e.map(x => x.textContent)")
    check("dropdown shows how many photos carry the tag", counts == ["2 photos"], str(counts))
    page.fill("#q", "zzzz")
    page.wait_for_timeout(150)
    check("no-match message shown",
          "No tag matches" in (page.text_content("#tagmenu") or ""))

    print("\n=== selecting a tag filters the grid ===")
    page.fill("#q", "lake")
    page.wait_for_timeout(150)
    page.click("#tagmenu div")
    page.wait_for_timeout(200)
    chip_names = page.eval_on_selector_all("#chips .tag", "e => e.map(x => x.firstChild.textContent)")
    check("chip appears in the search box", chip_names == ["Lake Photos"], str(chip_names))
    check("search text cleared after selection", page.input_value("#q") == "")
    check("grid filtered to the tagged cards", visible() == 2, f"{visible()} visible of {total}")
    # compare the SAME tag in both places - a card carries several chips
    chip_bg = page.eval_on_selector("#chips .tag", "e => getComputedStyle(e).backgroundColor")
    card_bg = page.evaluate("""() => {
        const el = [...document.querySelectorAll('.card .tag')]
            .find(e => e.firstChild.textContent === 'Lake Photos');
        return el ? getComputedStyle(el).backgroundColor : null; }""")
    check("chip color matches the same tag on a card", chip_bg == card_bg,
          f"{chip_bg} vs {card_bg}")

    print("\n=== a second chip WIDENS the results (OR, not AND) ===")
    one = visible()
    page.click("#q")
    page.fill("#q", "sunset")
    page.wait_for_timeout(150)
    page.click("#tagmenu div")
    page.wait_for_timeout(200)
    names = page.eval_on_selector_all("#chips .tag", "e => e.map(x => x.firstChild.textContent)")
    check("chips sorted alphabetically", names == sorted(names), str(names))
    check("adding a chip never shrinks the result set", visible() >= one,
          f"{one} -> {visible()} visible")
    check("union of both tags shown", visible() == 2, f"{visible()} visible of {total}")

    print("\n=== two tags with NO overlap still both show ===")
    # The case that matters: "Lake" on one photo, "Desert" on another, no photo has both.
    page.click("#chips .tag button"); page.wait_for_timeout(120)
    page.click("#chips .tag button"); page.wait_for_timeout(120)
    third = page.locator(".card").nth(3)
    third.locator(".taginput").click()
    third.locator(".taginput").type("Canyon,")
    page.wait_for_timeout(150)
    overlap = page.evaluate("""() => {
        let both = 0;
        for (const k in TAGS) {
          const t = TAGS[k].map(x => x.toLowerCase());
          if (t.includes('canyon') && t.includes('sunset')) both++;
        }
        return both; }""")
    check("no photo carries both tags", overlap == 0, f"{overlap} carry both")
    for term in ("canyon", "sunset"):
        page.click("#q"); page.fill("#q", term); page.wait_for_timeout(150)
        page.click("#tagmenu div"); page.wait_for_timeout(200)
    picked = page.eval_on_selector_all("#chips .tag", "e => e.map(x => x.firstChild.textContent)")
    check("both chips present", len(picked) == 2, str(picked))
    check("non-overlapping tags return BOTH photos, not zero",
          visible() == 2, f"{visible()} visible (AND would have given 0)")

    print("\n=== removing chips narrows back down ===")
    page.click("#chips .tag button")          # alphabetically first = Canyon
    page.wait_for_timeout(200)
    left = page.eval_on_selector_all("#chips .tag", "e => e.map(x => x.firstChild.textContent)")
    check("chip removed", left == ["Sunset"], str(left))
    check("back to the one photo for the remaining tag", visible() == 1, f"{visible()} visible")
    page.click("#chips .tag button")
    page.wait_for_timeout(200)
    check("all chips gone", page.eval_on_selector_all("#chips .tag", "e => e.length") == 0)
    check("everything visible again", visible() == total, f"{visible()} of {total}")

    print("\n=== keyboard: arrows and Enter ===")
    page.click("#q")
    page.fill("#q", "a")
    page.wait_for_timeout(150)
    n_opts = page.eval_on_selector_all("#tagmenu div", "e => e.length")
    if n_opts > 1:
        page.press("#q", "ArrowDown")
        page.wait_for_timeout(80)
        sel_idx = page.eval_on_selector_all(
            "#tagmenu div", "e => e.findIndex(x => x.classList.contains('sel'))")
        check("ArrowDown moves the highlight", sel_idx == 1, f"index {sel_idx}")
    page.press("#q", "Enter")
    page.wait_for_timeout(200)
    check("Enter selects the highlighted tag",
          page.eval_on_selector_all("#chips .tag", "e => e.length") == 1)
    page.click("#chips .tag button")
    page.wait_for_timeout(150)

    print("\n=== removing a tag from a card ===")
    n_before = len(chips_of(1))
    page.click(".card:nth-of-type(1) .tag button")
    page.wait_for_timeout(200)
    check("tag removed from the card", len(chips_of(1)) == n_before - 1, str(chips_of(1)))

    print("\n=== retiring a tag that survives on a hidden card ===")
    # The reported bug: a tag stays in the search box after you have deleted
    # every chip you can SEE, because one photograph still carrying it is hidden
    # by a band button, the folder picker or the near-duplicate toggle.
    pair = page.evaluate("""() => {
      const cs = [...document.querySelectorAll('.card')];
      for (let i = 0; i < cs.length; i++)
        for (let j = i + 1; j < cs.length; j++)
          if (cs[i].dataset.foldertop !== cs[j].dataset.foldertop)
            return {ids: [i, j], folder: cs[i].dataset.foldertop};
      return null;}""")
    check("the fixture has cards in two different folders", pair is not None, str(pair))
    ids, folder = pair["ids"], pair["folder"]
    for i in ids:
        card = page.locator(".card").nth(i)
        card.locator(".taginput").click()
        card.locator(".taginput").type("Retireme,")
        page.wait_for_timeout(200)
    check("tag applied to both", page.evaluate("() => tagCount('Retireme')") == 2,
          str(page.evaluate("() => tagCount('Retireme')")))

    page.select_option("#folder", folder); page.wait_for_timeout(250)
    stillvis = page.eval_on_selector_all(
        ".card:not(.hidden)",
        "e => e.filter(c => (c.dataset.tags||'').includes('|retireme|')).length")
    check("filtering to one folder hides the other tagged photograph",
          stillvis == 1, f"{stillvis} of the 2 tagged cards still visible")
    while page.eval_on_selector_all(".card:not(.hidden) .taglist .tag button",
                                    "e => e.length"):
        page.locator(".card:not(.hidden) .taglist .tag button").first.click()
        page.wait_for_timeout(180)
    check("deleting every VISIBLE chip leaves the tag alive, as it should",
          "Retireme" in page.evaluate("() => allTags()"),
          str(page.evaluate("() => allTags()")))

    page.click("#q"); page.fill("#q", "Retire"); page.wait_for_timeout(300)
    check("the dropdown offers a way to retire it",
          page.eval_on_selector_all("#tagmenu .delall", "e => e.length") == 1)
    check("and says how many photographs it is still on",
          page.eval_on_selector("#tagmenu .count", "e => e.textContent") == "1 photo",
          page.eval_on_selector("#tagmenu .count", "e => e.textContent"))
    # It must ASK first, and naming the tag and the count is the whole point.
    seen = {}
    def grab(d):
        seen["msg"] = d.message; d.dismiss()
    page.once("dialog", grab)
    page.locator("#tagmenu .delall").first.click(); page.wait_for_timeout(400)
    check("it asks before deleting", "msg" in seen, str(seen))
    check("the warning names the tag", "Retireme" in seen.get("msg", ""), seen.get("msg"))
    check("and says how far it reaches, grammatically",
          "the 1 photo that uses it" in seen.get("msg", ""), seen.get("msg"))
    check("and warns about the ones you cannot see",
          "hidden" in seen.get("msg", "").lower(), seen.get("msg"))
    check("canceling changes nothing",
          page.evaluate("() => tagCount('Retireme')") == 1,
          str(page.evaluate("() => tagCount('Retireme')")))

    page.once("dialog", lambda d: d.accept())
    page.locator("#tagmenu .delall").first.click(); page.wait_for_timeout(400)
    check("the tag is gone from the library",
          "Retireme" not in page.evaluate("() => allTags()"),
          str(page.evaluate("() => allTags()")))
    check("gone from the hidden card too, not just the visible ones",
          page.evaluate("() => tagCount('Retireme')") == 0)
    check("no chip left behind in the search box",
          "Retireme" not in str(page.eval_on_selector_all(
              "#chips .tag", "e => e.map(x => x.firstChild.textContent)")))
    check("removing a tag is not silent",
          "Retireme" in page.eval_on_selector("#toast", "e => e.textContent"),
          page.eval_on_selector("#toast", "e => e.textContent"))

    print("\n--- and it is undoable")
    page.locator("#toast button").click(); page.wait_for_timeout(400)
    check("Undo puts it back on every photograph",
          page.evaluate("() => tagCount('Retireme')") == 1,
          str(page.evaluate("() => tagCount('Retireme')")))
    check("including the one that was hidden",
          "Retireme" in page.evaluate("() => allTags()"))
    page.click("#q"); page.fill("#q", "Retire"); page.wait_for_timeout(250)
    page.once("dialog", lambda d: d.accept())
    page.locator("#tagmenu .delall").first.click(); page.wait_for_timeout(300)
    page.fill("#q", ""); page.select_option("#folder", "all"); page.wait_for_timeout(250)

    print("\n=== stored tags stay tidy ===")
    keeper = page.locator(".card").nth(2)
    keeper.locator(".taginput").click()
    keeper.locator(".taginput").type("Keeper,"); page.wait_for_timeout(200)
    check("no empty tag lists are persisted",
          page.evaluate("""() => {const o = JSON.parse(localStorage.getItem(STORE_KEY));
            return Object.keys(o).length > 0 && Object.values(o).every(v => v && v.length);}"""))

    print("\n=== persistence across a reload ===")
    kept = "() => JSON.stringify(Object.entries(TAGS).filter(e => e[1].length).sort())"
    state = page.evaluate(kept)
    page.reload()
    page.wait_for_selector(".card")
    page.wait_for_timeout(200)
    after = page.evaluate(kept)
    check("tags survive a reload via localStorage", after == state and "Keeper" in after, after)
    check("chips re-render after reload",
          page.eval_on_selector_all(".card .tag", "e => e.length") > 0)

    print("\n=== Load tags ===")
    attached = []
    def load(obj, name="mine.json"):
        body = obj if isinstance(obj, str) else json.dumps(obj)
        with page.expect_file_chooser() as fc:
            page.click("#loadtags")
        attached.append(fc.value.element.evaluate("e => e.isConnected"))
        fc.value.set_files({"name": name, "mimeType": "application/json",
                            "buffer": body.encode()})
        page.wait_for_timeout(350)
        return page.eval_on_selector("#toast", "e => e.textContent")
    keys = page.evaluate("() => [...grid.children].map(c => c.dataset.tagkey)")
    said = load("not json")
    check("a file that is not tags is refused", "not a tags file" in said, said)
    said = load({"Z:\\elsewhere.jpg": ["Lake"]})
    check("a file about other photographs changes nothing",
          "None of the photographs" in said and page.evaluate(kept) == after, said)
    page.once("dialog", lambda d: d.dismiss())
    load({keys[0]: ["Loaded"]})
    check("declining the question changes nothing", page.evaluate(kept) == after)
    page.once("dialog", lambda d: d.accept())
    said = load({keys[0]: ["Loaded", "loaded", "<b>x</b>", 7], keys[1]: ["Second"],
                 "Z:\\elsewhere.jpg": ["Lake"], "__proto__": ["Lake"]})
    check("it says how many it loaded, and how many are not here",
          "Tags loaded for 2 photos, 2 not in this report" in said, said)
    got = page.evaluate("() => TAGS")
    check("the file's tags take the place of the old ones, cleaned",
          {k: v for k, v in got.items() if v} == {keys[0]: ["bxb", "Loaded"], keys[1]: ["Second"]},
          str(got))
    check("and show on the card", "Loaded" in page.eval_on_selector_all(
        ".card .tag", "e => e.map(x => x.firstChild.textContent)"))
    page.locator("#toast button").click(); page.wait_for_timeout(200)
    check("Undo puts the earlier tags back", page.evaluate(kept) == after, page.evaluate(kept))
    with page.expect_download() as dl:
        page.click("#savetags")
    saved = Path(dl.value.path()).read_text(encoding="utf-8")
    page.evaluate("() => setTags({})"); load(saved)
    check("a saved file loads back as it was", page.evaluate(kept) == after, page.evaluate(kept))

    check("the picker is in the page while open, and gone after",
          all(attached) and page.eval_on_selector_all("input[type=file]", "e => e.length") == 0)

    print("\n=== free-text search still works ===")
    page.fill("#q", "DSC_0001")
    page.wait_for_timeout(200)
    check("filename search unaffected by tagging", 0 < visible() < total, f"{visible()} visible")
    page.fill("#q", "")
    page.wait_for_timeout(150)

    check("no JS errors during the whole session", not errors, str(errors[:3]))
    browser.close()

finish()

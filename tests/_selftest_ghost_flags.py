"""
The two flags that put more on a Ghost page: --all-photos and --show-hidden.

--all-photos adds the MAYBE and LOW photographs. --show-hidden adds the hidden
ones and a hide box under every photograph, so choices can be made from
anywhere; its save button brings them home as a file that Photo Scout takes
into tags.json. The checks that matter most are that each happens only when it was
asked for, that it asks first, that neither brings in what belongs to the other,
and that a choice made on the page reaches the local report as well.
"""
import argparse
import contextlib
import io
import json
import re
import shutil
from pathlib import Path

from _shared import Bench, check, finish, flat, rating_buttons, scorer  # noqa: E402
import _tools                                     # noqa: E402
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("ghost_flags")
import photo_scout as ps                          # noqa: E402
import photo_scout_ghost as pg                    # noqa: E402

# Only the scores decide the ratings here.
ps.blur_fault = lambda *a, **k: None


def payload(page, key):
    """One field of every photograph on a page, by file name; 0 where it has none."""
    page = json.loads(page)["root"]["children"][0]["html"] if page.startswith("{") else page
    found = re.search(r'class="psc-data">(.*?)</script>', page, re.S).group(1)
    return {p["n"]: p.get(key, 0) for p in json.loads(found.replace("<\\/", "</"))["p"]}


def all_photos():
    """Two photographs of each rating, and a copy of the first."""
    raw = [(7.4, 5.6), (6.3, 5.1), (5.7, 4.8), (4.2, 3.8)]
    bench = Bench(SCRATCH / "all_photos", ["2011-06-28 - Wyoming"] * 4 + ["2010-03-12 - Arches"] * 4,
                  scorer(lambda n: raw[(n - 1) % 4][0], lambda n: raw[(n - 1) % 4][1], subject=60.0),
                  copies=1, seed=78)
    OUT = bench.out
    scout, table, save_tags, publish = bench.scout, bench.table, bench.save_tags, bench.publish

    scout()
    start = table()
    path = {n: r["path"] for n, r in start.items()}
    GRADE = {n: r["verdict"] for n, r in start.items() if not r["dup_of"]}
    SHORT = {n for n, v in GRADE.items() if v in ("TOP PICK", "STRONG")}
    MAYBE = sorted(n for n, v in GRADE.items() if v == "MAYBE")
    LOW = sorted(n for n, v in GRADE.items() if v == "LOW")
    BUTTONS = ('data-band="MAYBE"', 'data-band="LOW"')

    def buttons(page):
        return [b for b in BUTTONS if b in json.loads(page)["root"]["children"][0]["html"]]

    print("=== --all-photos: without it ===")
    check("the library has all four ratings, and a near-duplicate",
          SHORT and MAYBE and LOW and {"TOP PICK", "STRONG"} <= set(GRADE.values())
          and len(start) == len(GRADE) + 1, str(GRADE))
    rc, log, page = publish()
    check("only the shortlist is published, and nothing is asked",
          rc == 0 and set(payload(page, "v")) == SHORT and "(--all-photos)" not in log, log[-400:])
    check("no Maybe or Low button", not buttons(page))
    check("the log counts two ratings", " strong" in log and " maybe" not in log)

    print("\n=== the warning ===")
    for how, kw in (("no stops it", {"answer": "n"}), ("so does nobody there to answer", {})):
        before = bench.uploads
        rc, log, page = publish("--all-photos", **kw)
        check(how + ", before any upload", rc == 1 and page is None and bench.uploads == before, log[-300:])
    check("it says how many, where, and who can see them",
          f"Includes {len(MAYBE + LOW)} rated MAYBE or LOW" in log and f"{len(GRADE)} photos, published" in log
          and "https://example.com/photos/" in log and "open to everyone" in log
          and "their ratings and notes" in log, log[:1500])
    rc, log, page = publish("--all-photos", "--status", "draft", answer="n")
    check("a draft is described as one", "draft (only for people signed in" in log)
    rc, log, page = publish("--all-photos", "--dry-run")
    check("a dry run asks nothing", rc == 0 and "Includes" in log and "[y/N]" not in log)

    print("\n=== with it ===")
    rc, log, page = publish("--all-photos", answer="y")
    check("yes: every rating is on the page", rc == 0 and payload(page, "v") == GRADE, str(payload(page, "v")))
    check("one of each group of near-duplicates, still", len(payload(page, "v")) == len(start) - 1)
    check("with a Maybe and a Low button", len(buttons(page)) == 2)
    check("the log counts all four", f"{len(MAYBE)} maybe, {len(LOW)} low" in log)
    rc, log, page = publish("--all-photos", "--yes")
    check("--yes answers in advance", rc == 0 and payload(page, "v") == GRADE)
    rc, log, page = publish("--all-photos", "--limit", str(len(SHORT)))
    check("cut to the shortlist by --limit, there is nothing to ask", rc == 0 and set(payload(page, "v")) == SHORT)
    rc, log, page = publish()
    check("published without it again, they are off the page", set(payload(page, "v")) == SHORT and not buttons(page))

    print("\n=== hidden photographs ===")
    save_tags({"hidden_photos": [path[MAYBE[0]]]})
    away = Path(path[LOW[0]]).parent / "hide_from_photo_scout"
    away.mkdir()
    shutil.move(path[LOW[0]], away / LOW[0])
    shown = set(GRADE) - {MAYBE[0], LOW[0]}
    rc, log, page = publish("--all-photos", "--yes")
    check("neither kind comes in", rc == 0 and set(payload(page, "v")) == shown, str(payload(page, "v")))
    asked = []
    real = pg.confirm
    pg.confirm = lambda q, y: asked.append(q) or True
    rc, log, page = publish("--all-photos", "--show-hidden")
    pg.confirm = real
    check("with --show-hidden too: one question for both, and both warnings",
          len(asked) == 1 and "(--all-photos)" in log and "Includes 1 hidden photo (--show-hidden)" in log
          and "without --all-photos and --show-hidden" in flat(log), str(asked))
    check("the ticked one is there, the one in the folder is not", set(payload(page, "v")) == shown | {MAYBE[0]})
    rc, log, page = publish("--show-hidden", "--yes")
    check("--show-hidden alone does not bring in a MAYBE", set(payload(page, "v")) == SHORT)
    shutil.move(away / LOW[0], path[LOW[0]])
    away.rmdir()
    save_tags({})
    rc, log, page = publish("--all-photos", "--yes")
    if page is None or MAYBE[0] not in payload(page, "v"):
        check("a photograph unhidden since is back", False, log[-300:])
    else:
        check("a photograph unhidden since is mentioned", "you had hidden" in log, log[-300:])

    print("\n=== a calibration from before the names changed ===")
    cal = OUT / "calibration.json"
    cal.write_text(json.dumps({"VERDICT_BANDS": [[78, "TOP PICK"], [66, "STRONG"], [54, "MAYBE"], [0, "PASS"]]}),
                   encoding="utf-8")
    scout("--report-only")
    check("the names are the script's", {r["verdict"] for r in table().values()}
          == {"TOP PICK", "STRONG", "MAYBE", "LOW"}, str({r["verdict"] for r in table().values()}))
    cal.unlink()

    print("\n=== in a browser ===")
    publish("--dry-run", "--all-photos")
    sync_playwright = _tools.find_browser()
    if not sync_playwright:
        return
    with sync_playwright() as pw:
        br = pw.chromium.launch()
        errors = []
        for size, what in (({"width": 1400, "height": 950}, ""), ({"width": 390, "height": 844}, " on a phone")):
            P = br.new_context(viewport=size).new_page()
            P.on("pageerror", lambda e: errors.append(str(e)))
            P.goto((OUT / pg.DRYRUN_HTML).as_uri()); P.click(".psc-vall"); P.wait_for_timeout(300)
            def names():
                return sorted(P.eval_on_selector_all(".psc-card:not(.psc-hidden)", "e => e.map(c => c.dataset.name)"))
            check("everything is there" + what, names() == sorted(GRADE), str(names()))
            by_rating = {r: [n for n, g in GRADE.items() if g == r] for r in ("TOP PICK", "STRONG", "MAYBE", "LOW")}
            rating_buttons(P, "data-band", names, by_rating, what)
            colors = P.eval_on_selector_all(".psc-badge", "e => [...new Set(e.map(b => getComputedStyle(b).backgroundColor))]")
            check("each rating has its own color" + what, len(colors) == 4 and "rgba(0, 0, 0, 0)" not in colors, str(colors))
            check("the page does not slide sideways" + what, P.evaluate(
                "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"))
        # The local report has the same buttons.
        scout("--report-only")
        scout("--report-only", "--strong-top")
        L = br.new_context(viewport={"width": 1400, "height": 950}).new_page()
        L.on("pageerror", lambda e: errors.append(str(e)))
        L.goto((OUT / "report.html").as_uri()); L.click("#views button[data-view='all']")
        rating_buttons(L, "data-f", lambda: L.eval_on_selector_all(
            ".card:not(.hidden)", "e => e.map(c => c.dataset.name)"), by_rating, " in the local report")
        L.click("#views button[data-view='folders']")
        L.click('button[data-f="MAYBE"]'); L.click('button[data-f="LOW"]'); L.wait_for_timeout(150)
        check("the folder index counts the mix", f"{len(MAYBE + LOW)} shown" in L.inner_text("#shown"),
              L.inner_text("#shown"))
        # With two ratings, both would be All, so a click switches.
        publish("--dry-run")
        for page, attr in ((OUT / pg.DRYRUN_HTML, "data-band"), (OUT / "report_strong_top.html", "data-f")):
            L.goto(page.as_uri())
            L.click(f'button[{attr}="TOP PICK"]'); L.click(f'button[{attr}="STRONG"]')
            check(f"{page.name}: with two ratings, one at a time", L.eval_on_selector_all(
                f"button[{attr}].on", "(e, a) => e.map(b => b.getAttribute(a))", attr) == ["STRONG"])
        publish("--dry-run", "--all-photos", "--show-hidden", "--hearts-url", "/hearts")
        P.reload(); P.wait_for_timeout(300)
        bar = P.locator(".psc-bar").bounding_box()["height"]
        check("with everything on, the menu takes under 30% of a phone's screen", bar < 844 * .3, f"{bar:.0f}px")
        check("no page errors anywhere", not errors, "; ".join(errors[:3]))
        br.close()


def show_hidden():
    """Six different photographs, and three copies of a seventh, all on the shortlist."""
    bench = Bench(SCRATCH / "show_hidden", ["2011-06-28 - Wyoming"] * 4 + ["2010-03-12 - Arches/Publish"] * 3,
                  scorer(lambda n: 6.6 + n * 0.01, 6.4), copies=2, all_top=True)
    LIB, OUT = bench.lib, bench.out
    scout, table, save_tags, publish = bench.scout, bench.table, bench.save_tags, bench.publish

    scout()
    start = table()
    pid = {n: ps.load_library(OUT).photo_id(str(Path(r["path"]).relative_to(LIB))) for n, r in start.items()}
    path = {n: r["path"] for n, r in start.items()}
    COPIES = {n for n, r in start.items() if r["dup_of"]}
    KEEPER = next(n for n, r in start.items() if not r["dup_of"]
                  and any(x["dup_of"] == r["path"] for x in start.values()))
    ALONE, OTHER, THIRD = "DSC_0004.JPG", "DSC_0005.JPG", "DSC_0006.JPG"
    ONLINE = set(start) - COPIES
    LEFTOVERS = ("psc-savehid", "psc-shows", "psc-hide", "setHidden", "HIDE{", '"h":1')

    def saved():
        return json.loads((OUT / "tags.json").read_text(encoding="utf-8"))

    def web(hidden=(), unhidden=(), name="psc-web-hidden.json"):
        """The file Save hidden downloads."""
        (OUT / name).write_text(json.dumps({"hidden": [pid[n] for n in hidden],
                                            "unhidden": [pid[n] for n in unhidden]}), encoding="utf-8")

    print("\n\n=== --show-hidden: without it there is nothing of it ===")
    rc, log, page = publish()
    check("nothing hidden: published without a question", rc == 0 and set(payload(page, "h")) == ONLINE)
    check("no hide boxes, buttons or code", not any(x in page for x in LEFTOVERS),
          str([x for x in LEFTOVERS if x in page]))
    save_tags({"hidden_photos": [path[KEEPER], path[ALONE]], path[OTHER]: ["Lake"]})

    print("\n=== the warning ===")
    for how in ({}, {"answer": "y"}):
        rc, log, page = publish(**how)
        check("without the flag they are left out and nothing is asked" + (", at a keyboard" if how else ""),
              rc == 0 and set(payload(page, "h")) == ONLINE - {KEEPER, ALONE} and "(2 hidden, left out)" in log
              and "(--show-hidden)" not in log and "[y/N]" not in log and not any(x in page for x in LEFTOVERS), log[-300:])
    rc, log, page = publish("--show-hidden", answer="y")
    check("with it, it says what that means",
          "Anyone who can open the page sees these photos." in flat(log) and "open to everyone" in log
          and "leaves their images in Ghost, open to anyone with their link" in flat(log)
          and "--ghost-cleanup list" in flat(log) and "--s3-delete" not in log, log[:1500])
    rc, log, page = publish("--show-hidden", "--status", "draft", "--access", "members", answer="y")
    check("a draft is described as one", "draft (only for people signed in" in log)
    check("yes: they are on it, marked, among the rest",
          payload(page, "h") == {n: int(n in (KEEPER, ALONE)) for n in ONLINE}, str(payload(page, "h")))
    check("and it says how to take them off", "Save tags & hidden" in log and "without --show-hidden" in log
          and "--ghost-cleanup" in log, log[-500:])
    check("no path is published", str(LIB) not in page and "hidden_photos" not in page)
    away = LIB / "2010-03-12 - Arches" / "hide_from_photo_scout"
    away.mkdir()
    shutil.move(path[ALONE], away / ALONE)
    rc, log, page = publish("--show-hidden", "--yes")
    check("one in a hide_from_photo_scout folder is left out even so, though ticked as well",
          rc == 0 and ALONE not in payload(page, "h") and payload(page, "h")[KEEPER] == 1)
    shutil.move(away / ALONE, path[ALONE])
    away.rmdir()
    rc, log, page = publish("--show-hidden", answer="n")
    check("no stops it", rc == 1 and page is None)
    rc, log, page = publish("--show-hidden")
    check("so does having nobody there to answer", rc == 1 and page is None)
    rc, log, page = publish("--show-hidden", "--yes", "--access", "members")
    check("--yes answers in advance", rc == 0 and payload(page, "h")[KEEPER] == 1
          and "photos, published, members only" in log, log[:900])
    rc, log, page = publish("--show-hidden", "--no-tags", "--yes")
    check("it works on a page without tags", ">Save hidden<" in page.replace('\\"', '"') and "psc-taginput" not in page)
    save_tags({}); (OUT / ps.HIDDEN_FILE).unlink()
    rc, log, page = publish("--show-hidden")
    check("with nothing hidden yet it asks nothing, and the hide boxes are there to start with",
          rc == 0 and "  ! " not in log and set(payload(page, "h")) == ONLINE and "psc-savehid" in page, log[-300:])
    save_tags({"hidden_photos": [path[KEEPER], path[ALONE]], path[OTHER]: ["Lake"]})
    rc, log, page = publish()
    check("published without it again, nothing is left of it, and the images are mentioned",
          not any(x in page for x in LEFTOVERS) and KEEPER not in page and "uploaded to Ghost earlier" in flat(log))

    print("\n=== bringing the choices home ===")
    web(hidden=[OTHER], unhidden=[ALONE])
    log = scout("--report-only")
    check("a report run takes them in", set(saved()["hidden_photos"]) == {path[KEEPER], path[OTHER]}, str(saved()))
    check("and leaves the tags alone", saved()[path[OTHER]] == ["Lake"])
    check("and says so", "1 photograph(s) hidden, 1 shown again" in log, log[-700:])
    check("unhiding there is not mistaken for an accident", "no longer are" not in log)
    check("the CSV follows", OTHER not in table() and ALONE in table())
    check("the file is set aside, and used once", not (OUT / "psc-web-hidden.json").exists()
          and (OUT / "psc-web-hidden.json.done").exists() and "From Ghost:" not in scout("--report-only"))
    web(hidden=[ALONE], name="psc-web-hidden (1).json")
    rc, log, page = publish()
    check("publishing takes them in as well, whatever the browser called the file",
          rc == 0 and set(payload(page, "h")) == ONLINE - {KEEPER, OTHER, ALONE}, log[-400:])
    web(unhidden=[KEEPER])
    rc, log, page = publish()
    check("unhiding a photograph brings back its near-duplicates, and does not ask twice",
          rc == 0 and KEEPER in payload(page, "h") and "you had hidden" not in log
          and not {path[n] for n in COPIES} & set(saved()["hidden_photos"]))
    save_tags({"hidden_photos": [path[c] for c in COPIES][:1]})
    web(hidden=[KEEPER])
    scout("--report-only")
    check("hiding one whose near-duplicate is ticked already adds nothing", len(saved()["hidden_photos"]) == 1)

    print("\n--- files that are not what they should be")
    before = saved()
    for bad in ("{ broken", "[]", '{"hidden": 5, "unhidden": []}', '{"hidden": []}'):
        (OUT / "psc-web-hidden.json").write_text(bad, encoding="utf-8")
        log = scout("--report-only")
        check(f"{bad!r} is refused, loudly, and left there", "NOT hidden" in log and saved() == before
              and (OUT / "psc-web-hidden.json").exists())
    (OUT / "psc-web-hidden.json").write_text(json.dumps(
        {"hidden": ["f" * 16, "../../etc", 7, None], "unhidden": []}), encoding="utf-8")
    log = scout("--report-only")
    check("ids it does not know are counted and ignored", "4 more are no longer in the library" in log
          and saved() == before, log[-400:])
    web(hidden=[OTHER])
    (OUT / "tags.json").write_text("{ broken", encoding="utf-8")
    log = scout("--report-only")
    check("a broken tags.json is never written over", "were not taken in" in log
          and (OUT / "tags.json").read_text(encoding="utf-8") == "{ broken"
          and (OUT / "psc-web-hidden.json").exists())
    rc, log, page = publish()
    check("and stops a publish", rc == 2 and page is None)
    (OUT / "psc-web-hidden.json").unlink()
    (OUT / "tags.json").unlink()
    web(hidden=[OTHER])
    scout("--report-only")
    check("with no tags.json yet, one is made", saved() == {"hidden_photos": [path[OTHER]]})

    print("\n=== in a browser ===")
    save_tags({"hidden_photos": [path[KEEPER], path[ALONE]]})
    scout("--report-only")
    rc, log, _ = publish("--dry-run", "--show-hidden")
    check("a dry run shows it without asking", rc == 0 and "(--show-hidden)" in log and "[y/N]" not in log, log[:900])
    sync_playwright = _tools.find_browser()
    if not sync_playwright:
        return
    with sync_playwright() as pw:
        br = pw.chromium.launch()
        ctx = br.new_context(viewport={"width": 1400, "height": 950}, accept_downloads=True)
        errors = []
        P = ctx.new_page()
        P.on("pageerror", lambda e: errors.append(str(e)))
        P.goto((OUT / pg.DRYRUN_HTML).as_uri()); P.wait_for_timeout(400)
        HB, VB = ".psc-showhid", ".psc-showvis"

        def names():
            return set(P.eval_on_selector_all(".psc-card:not(.psc-hidden)", "e => e.map(c => c.dataset.name)"))

        def tick(n):
            P.locator(f'.psc-card[data-name="{n}"] .psc-hide input').click(); P.wait_for_timeout(150)

        def tiles():
            return {k: int(v.split()[0]) for k, v in P.eval_on_selector_all(".psc-fold",
                "e => e.filter(x => x.style.display !== 'none').map(x => "
                "[x.querySelector('.psc-foldname').textContent, x.querySelector('.psc-foldmeta').textContent])")}

        check("it opens on Visible, folders counting only those", tiles() == {"Wyoming": 3, "Arches": 2}, str(tiles()))
        check("the Hidden button says how many", P.inner_text(HB) == "Hidden (2)")
        P.click(HB); P.wait_for_timeout(150)
        check("both on: the folders count both", tiles() == {"Wyoming": 4, "Arches": 3}, str(tiles()))
        P.click(VB); P.wait_for_timeout(150)
        check("only Hidden: just those", tiles() == {"Wyoming": 1, "Arches": 1}, str(tiles()))
        P.click(".psc-fold:has-text('Arches')"); P.wait_for_timeout(250)
        check("and inside a folder", names() == {ALONE} and "1 photo" in P.inner_text(".psc-crumbn"),
              P.inner_text(".psc-crumbn"))
        tick(ALONE)
        check("unhiding the last one there leaves a message, not a blank", not names()
              and "No hidden photograph here" in P.inner_text(".psc-empty"))
        P.click(".psc-vall"); P.click(VB); P.click(HB); P.wait_for_timeout(200)
        check("back on Visible it is among the rest", names() == ONLINE - {KEEPER}, str(names()))
        tick(OTHER)
        check("ticking hide takes one away, with an Undo",
              OTHER not in names() and f"Hidden: {OTHER}" in P.inner_text(".psc-toast"))
        P.click(".psc-toast button"); P.wait_for_timeout(150)
        check("which works", OTHER in names())
        tick(OTHER)
        check("Save hidden shows there is something to save", P.inner_text(".psc-savehid") == "Save tags & hidden *")
        check("it is the only save button", P.locator(".psc-save").count() == 0)
        box = P.locator(f'.psc-card[data-name="{THIRD}"] .psc-taginput'); box.fill("Lake"); box.press("Enter")
        P.reload(); P.wait_for_timeout(400)
        check("choices survive a reload", OTHER not in names() and ALONE in names(), str(names()))
        P.click(HB); P.wait_for_timeout(150)
        check("both on: hidden ones are marked", P.eval_on_selector_all(".psc-card.psc-hid:not(.psc-hidden)",
              "e => e.map(c => c.dataset.name).sort()") == sorted([KEEPER, OTHER]))
        with P.expect_download() as dl:
            P.click(".psc-savehid")
        check("the file has a name Photo Scout looks for", dl.value.suggested_filename == "psc-web-hidden.json")
        P.once("dialog", lambda d: d.accept())
        tick(OTHER)
        with P.expect_file_chooser() as fc:
            P.click(".psc-load")
        fc.value.set_files(dl.value.path()); P.wait_for_timeout(300)
        check("loaded back, the page has the choices and the tags again", P.locator(
              f'.psc-card[data-name="{OTHER}"] .psc-hide input').is_checked() and P.locator(
              f'.psc-card[data-name="{THIRD}"] .psc-tag').count() == 1)
        P.goto((OUT / "report.html").as_uri()); P.wait_for_timeout(300)
        check("the local report still has the earlier choices",
              set(P.evaluate("[...HIDES]")) == {path[KEEPER], path[ALONE]})
        shutil.copy(dl.value.path(), OUT / "psc-web-hidden.json")
        check("only the changes are in it, with the tags", json.loads((OUT / "psc-web-hidden.json").read_text(encoding="utf-8"))
              == {"hidden": [pid[OTHER]], "unhidden": [pid[ALONE]], pid[THIRD]: ["Lake"]})
        scout("--report-only")
        P.reload(); P.wait_for_timeout(300)
        check("after a run the local report has the ones from the web, both ways",
              set(P.evaluate("[...HIDES]")) == {path[KEEPER], path[OTHER]}, str(P.evaluate("[...HIDES]")))
        publish("--dry-run", "--show-hidden")
        P.goto((OUT / pg.DRYRUN_HTML).as_uri()); P.wait_for_timeout(400)
        check("published again, the page has nothing left to save",
              P.inner_text(".psc-savehid") == "Save tags & hidden" and P.inner_text(HB) == "Hidden (2)")
        P.locator(".psc-tag button").first.click()
        P.click(".psc-savehid"); P.wait_for_timeout(100)
        check("and says so", "Nothing has changed" in P.inner_text(".psc-toast"))
        publish("--dry-run")
        P.reload(); P.wait_for_timeout(400)
        check("without the flag there are no boxes or buttons, and it works",
              P.locator(".psc-hide, .psc-shows, .psc-savehid").count() == 0 and names() == ONLINE - {KEEPER, OTHER})

        for how in (["--no-tags"], []):
            publish("--dry-run", "--show-hidden", "--hearts-url", "/hearts", *how)
            P.goto((OUT / pg.DRYRUN_HTML).as_uri()); P.click(".psc-vall"); P.wait_for_timeout(300)
            rows = P.evaluate("""() => { const by = {};
                for (const c of document.querySelectorAll('.psc-card:not(.psc-hidden)')) {
                  const box = c.getBoundingClientRect(), y = e => { const r = c.querySelector(e).getBoundingClientRect();
                    return Math.round(box.bottom - (r.top + r.bottom) / 2); };
                  (by[Math.round(box.top)] ||= []).push([y('.psc-hide'), y('.psc-hearts')]); }
                return Object.values(by); }""")
            check("hide and the heart share a line, level across each row of cards" + (", without tags" if how else ""),
                  all(abs(v - row[0][0]) <= 2 for row in rows for pair in row for v in pair), str(rows))

        publish("--dry-run", "--show-hidden")
        ph = br.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True).new_page()
        ph.on("pageerror", lambda e: errors.append(str(e)))
        ph.goto((OUT / pg.DRYRUN_HTML).as_uri()); ph.wait_for_timeout(400)
        ph.click(".psc-vall"); ph.wait_for_timeout(300)
        check("on a phone the page does not slide sideways", ph.evaluate(
            "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"))
        size = ph.locator(".psc-card:not(.psc-hidden) .psc-hide").first.bounding_box()
        check("and the hide box is big enough to tap", size["height"] >= 24 and size["width"] >= 24, str(size))
        bar = ph.locator(".psc-bar").bounding_box()["height"]
        check("and the menu takes under a quarter of the screen", bar < 844 / 4, f"{bar:.0f}px")
        check("no page errors anywhere", not errors, "; ".join(errors[:3]))
        br.close()


def in_a_bucket():
    """With --s3-upload the warnings name the flag that removes the images."""
    print("\n\n=== the warnings with --s3-upload ===")
    def said(short, extra, held=0):
        args = argparse.Namespace(s3_upload="b/f", all_photos=bool(extra), show_hidden=bool(held))
        items = [{"verdict": "STRONG"}] * short + [{"verdict": "LOW"}] * extra
        return " ".join(pg.plan_for(args, items, held, []).notes)
    log = said(9, 0, 1)
    check("--show-hidden: --s3-delete soft", "without --show-hidden and add --s3-delete soft" in log
          and "--ghost-cleanup" not in log and "with their link" not in log, log)
    log = said(4, 6)
    check("--all-photos: force, when more than half would go",
          "without --all-photos and add --s3-delete force" in log and "can't be undone" in log, log)
    log = said(5, 5)
    check("and soft when it is not", "--s3-delete soft" in log and "force" not in log, log)
    log = said(5, 4, 2)
    check("counting both together", "without --all-photos and --show-hidden" in log and "force" in log, log)


all_photos()
show_hidden()
in_a_bucket()
finish()

"""
Hiding photographs from the report.

A tick in a card's hide box has to take the
photograph and its near-duplicates off the page at once, and, once the tags are
saved, out of the CSV files and out of anything published to Ghost. The checks
that matter most are the ones about photographs coming BACK: a tags.json that is
broken, or older, or saved from the other report must not quietly publish
something that was hidden.
"""
import contextlib
import io
import json
from pathlib import Path


from _shared import Bench, check, finish, scorer         # noqa: E402
import _tools                                     # noqa: E402
from _scratch import scratch                      # noqa: E402
SCRATCH = scratch("hide")
import photo_scout as ps                          # noqa: E402



# Six different photographs, and three copies of a seventh.
bench = Bench(SCRATCH, ["2011-06-28 - Wyoming"] * 4 + ["2010-03-12 - Arches/Publish"] * 3,
              scorer(lambda n: 6.6 + n * 0.01, 6.4), copies=2, all_top=True)
LIB, OUT = bench.lib, bench.out
scout, table, save_tags, publish = bench.scout, bench.table, bench.save_tags, bench.publish

scout()
start = table()
KEEPER = next(n for n, r in start.items()
              if not r["dup_of"] and any(x["dup_of"] == r["path"] for x in start.values()))
COPIES = sorted(n for n, r in start.items() if r["dup_of"])
TRIO = {KEEPER, *COPIES}
path = {n: r["path"] for n, r in start.items()}
check("nine photographs, three of them copies of each other",
      len(start) == 9 and len(TRIO) == 3 and len(COPIES) == 2, str(sorted(TRIO)))
check("with nothing hidden, no record is written", not (OUT / ps.HIDDEN_FILE).exists())

print("\n=== the CSV files ===")
# A copy is tagged, not the one on show: the group has to go together.
save_tags({"hidden_photos": [path[COPIES[0]]], path["DSC_0004.JPG"]: ["Lake"]})
log = scout("--report-only")
check("the photograph and both near-duplicates leave report.csv",
      set(table()) == set(start) - TRIO, str(sorted(table())))
check("and shortlist.csv", not TRIO & set(table("shortlist.csv")) and table("shortlist.csv"))
check("tags are untouched", table()["DSC_0004.JPG"]["tags"] == "Lake")
check("and the list is not taken for one", "ignored" not in log, log[-400:])
check("the run says so", "3 photographs hidden in the report are left out" in log)
check("the report still holds them, to be unhidden",
      all(f'data-name="{n}"' in (OUT / "report.html").read_text(encoding="utf-8") for n in TRIO))
scout("--report-only", "--strong-top")
check("the shortlist CSV leaves them out too", not TRIO & set(table("report_strong_top.csv")))

print("\n=== a tags.json that would bring them back ===")
good = (OUT / "tags.json").read_text(encoding="utf-8")
(OUT / "tags.json").write_text("{ broken", encoding="utf-8")
log = scout("--report-only")
check("a broken file brings nothing back", not TRIO & set(table()), log[-300:])
save_tags({"hidden_photos": "oops"})
check("nor does a damaged list", not TRIO & set(table() if scout("--report-only") else ()))
save_tags({path["DSC_0004.JPG"]: ["Lake"]})
log = scout("--report-only")
check("one without the list warns, naming them",
      "WARNING" in log and "3 photographs that were hidden no longer are" in log
      and path[KEEPER] in log, log[-600:])
log = scout("--report-only")
check("once, not on every run", "no longer are" not in log)
(OUT / "tags.json").write_text(good, encoding="utf-8")
check("hidden again: gone again", not TRIO & set(table() if scout("--report-only") else ()))
moved = str(LIB / "2011-06-28 - Wyoming" / "GONE.JPG")
save_tags({"hidden_photos": [path[COPIES[0]], moved]})
check("a hidden photograph that has moved is mentioned",
      "1 hidden photograph(s) in tags.json are no longer where they were" in scout("--report-only"))
(OUT / "tags.json").write_text(good, encoding="utf-8")
before = (OUT / ps.HIDDEN_FILE).read_text(encoding="utf-8")
log = scout("--reset", "--yes")
check("--reset keeps the record with the tags, and they stay hidden",
      (OUT / ps.HIDDEN_FILE).exists() and not TRIO & set(table())
      and f"make them: {ps.HIDDEN_FILE}" not in log, before[:80])

print("\n=== hidden stays hidden when the near-duplicates are regrouped ===")
# A new score can move a near-duplicate out of a hidden photograph's group. It
# was hidden, nobody unhid it, so that has to be noticed too.
c = ps.Cache(OUT / "scores.sqlite3")
loose = next(n for n in COPIES if n != COPIES[0])
c.conn.execute("UPDATE photos SET phash = '0123456789abcdef' WHERE filename = ?", (loose,))
c.commit()
with contextlib.redirect_stdout(io.StringIO()) as buf:
    ps.run_dedup(c, LIB); ps.build_reports(c, OUT, LIB)
check("the run warns about the one that left the group", "1 photographs that were hidden no longer are"
      in buf.getvalue() and path[loose] in buf.getvalue(), buf.getvalue()[-400:])
check("and publishing would ask", path[loose] in ps.load_hide_record(OUT)[1])
c.close()
scout("--reset", "--yes")
check("grouped again, it is hidden again", loose not in table()
      and path[loose] not in ps.load_hide_record(OUT)[1], str((sorted(table()), ps.load_hide_record(OUT))))

print("\n=== publishing ===")


rc, log, page = publish()
check("the hidden group is not on the page", rc == 0 and page and not any(n in page for n in TRIO),
      log[-400:])
check("everything else is", all(n in page for n in set(start) - TRIO))
check("the run counts what it left out", "(1 hidden, left out)" in log, log[-600:])
check("nor is the list itself", "hidden_photos" not in page)

save_tags({"hidden_photos": [path["DSC_0004.JPG"], path[KEEPER]]})
rc, log, page = publish()
check("hiding one already uploaded takes it off the page",
      rc == 0 and "DSC_0004.JPG" not in page)
check("and says its images are still on Ghost, and what clears them",
      "1 hidden photo(s) were uploaded to Ghost earlier" in log and "--ghost-cleanup" in log)

save_tags({})
rc, log, page = publish()
check("hidden before and not now: nobody there to ask, so nothing is published",
      rc == 1 and page is None and "2 photo(s) you had hidden will show" in log, log[-500:])
rc, log, page = publish(answer="n")
check("asked and answered no: nothing is published", rc == 1 and page is None)
rc, log, page = publish("--dry-run")
check("a dry run warns without asking", rc == 0 and "you had hidden" in log)
scout("--report-only")
rc, log, page = publish(answer="n")
check("rebuilding the report in between does not lose the question",
      rc == 1 and page is None and "2 photo(s) you had hidden will show" in log)
rc, log, page = publish(answer="y")
check("answered yes: they are published", rc == 0 and KEEPER in page and "DSC_0004.JPG" in page)
rc, log, page = publish()
check("and it does not ask again", rc == 0 and "you had hidden" not in log and page)
(OUT / "tags.json").write_text("{ broken", encoding="utf-8")
rc, log, page = publish()
check("a tags.json that can't be read stops the publish, saying why",
      rc == 2 and page is None and "Nothing was published" in log, log[-300:])

print("\n=== in a browser ===")
save_tags({"hidden_photos": [path["DSC_0005.JPG"]]})
scout("--report-only"); scout("--report-only", "--strong-top")
sync_playwright = _tools.browser()
with sync_playwright() as pw:
    br = pw.chromium.launch()
    ctx = br.new_context(viewport={"width": 1400, "height": 950}, accept_downloads=True)
    errors = []

    def open_page(name="report.html"):
        P = ctx.new_page()
        P.on("pageerror", lambda e: errors.append(str(e)))
        P.on("dialog", lambda d: d.accept())
        P.goto((OUT / name).as_uri()); P.wait_for_timeout(300)
        P.click("#views [data-view='all']"); P.wait_for_timeout(300)
        return P

    def names(P):
        return set(P.eval_on_selector_all(".card:not(.hidden)", "e => e.map(c => c.dataset.name)"))

    def card(P, n):
        return P.locator(f'.card[data-name="{n}"]')

    P = open_page()
    SHOWN = set(start) - set(COPIES) - {"DSC_0005.JPG"}
    check("what tags.json hides starts hidden", names(P) == SHOWN, str(names(P)))
    HB, VB = "#showhid", "#showvis"
    check("the Hidden button says how many", P.inner_text(HB) == "Hidden (1)", P.inner_text(HB))
    check("and Visible is the one on", P.evaluate("[visBtn, hidBtn].map(b => b.ariaPressed).join()")
          == "true,false")

    card(P, KEEPER).locator(".hidebox").click(); P.wait_for_timeout(200)
    check("ticking hide takes the card away", names(P) == SHOWN - {KEEPER})
    check("the message counts the near-duplicates",
          f"Hidden: {KEEPER} and 2 near-duplicates" in P.inner_text("#toast"), P.inner_text("#toast"))
    P.check("#dups"); P.wait_for_timeout(200)
    check("showing near-duplicates does not show the hidden ones", not TRIO & names(P))
    P.uncheck("#dups")
    P.click("#toast button"); P.wait_for_timeout(200)
    check("Undo brings it back", names(P) == SHOWN and not card(P, KEEPER).locator(".hidebox").is_checked())

    box = card(P, KEEPER).locator(".taginput")
    box.fill("hide_from_photo_scout"); box.press("Enter"); P.wait_for_timeout(200)
    check("the folder's name typed as a tag is only a tag", names(P) == SHOWN
          and card(P, KEEPER).locator(".tag").count() == 1)
    card(P, KEEPER).locator(".tag button").click()

    card(P, KEEPER).locator(".hidebox").focus(); P.keyboard.press("Space"); P.wait_for_timeout(200)
    check("the keyboard can hide one, and moves on to the next card on show",
          names(P) == SHOWN - {KEEPER} and P.evaluate("document.activeElement.className + ' ' + "
          "!document.activeElement.closest('.card').classList.contains('hidden')") == "hidebox true")
    P.reload(); P.wait_for_timeout(400)
    check("it survives a reload", names(P) == SHOWN - {KEEPER})

    P.click(HB); P.check("#dups"); P.wait_for_timeout(200)
    check("turning Hidden on as well brings them all into view, ticked",
          names(P) == set(start) and all(card(P, n).locator(".hidebox").is_checked() for n in TRIO))
    check("marked as hidden", all("hid" in card(P, n).get_attribute("class").split() for n in TRIO))
    card(P, COPIES[0]).locator(".hidebox").click(); P.wait_for_timeout(200)
    check("unticking any one of them unhides the group",
          not any(card(P, n).locator(".hidebox").is_checked() for n in TRIO))
    card(P, "DSC_0005.JPG").locator(".hidebox").click(); P.wait_for_timeout(200)
    check("with none left hidden, the two buttons go away", not P.is_visible("#shows"))

    print("\n--- Visible and Hidden")
    P.uncheck("#dups")
    for n in (KEEPER, "DSC_0004.JPG"):
        card(P, n).locator(".hidebox").click()
    P.wait_for_timeout(200)
    BOTH, HIDDEN = set(start) - set(COPIES), TRIO | {"DSC_0004.JPG"}
    check("hiding brings the buttons, with Visible on", P.is_visible("#shows") and
          names(P) == BOTH - HIDDEN and P.inner_text(HB) == "Hidden (4)", P.inner_text("#shows"))
    P.click(HB); P.wait_for_timeout(200)
    check("both on: both, with near-duplicates behind their checkbox", names(P) == BOTH)
    P.click(VB); P.wait_for_timeout(200)
    check("only Hidden: the hidden ones, near-duplicates included", names(P) == HIDDEN, str(names(P)))
    check("and that checkbox is put away", not P.is_visible("#duplabel"))
    P.click(HB); P.wait_for_timeout(200)
    check("turning off the last one turns the other on", names(P) == BOTH - HIDDEN)
    P.click(VB); P.wait_for_timeout(200)
    check("either way round", names(P) == HIDDEN)
    P.fill("#q", "DSC_0004"); P.wait_for_timeout(300)
    check("search works on the hidden ones", names(P) == {"DSC_0004.JPG"})
    P.fill("#q", "zzz"); P.wait_for_timeout(300)
    check("and says when nothing matches", "No hidden photograph matches" in P.inner_text("#empty"))
    P.fill("#q", ""); P.wait_for_timeout(300)

    print("\n--- the same in the folders")
    def tiles():
        return {t.split("\n")[0]: int(t.split("\n")[1].split()[0]) for t in
                P.eval_on_selector_all(".fold", "e => e.filter(x => x.style.display !== 'none')"
                    ".map(x => x.querySelector('.foldname').textContent + '\\n' + "
                    "x.querySelector('.foldmeta').textContent)")}
    P.click("#views [data-view='folders']"); P.wait_for_timeout(200)
    check("only Hidden: each folder counts its hidden ones", tiles() == {"Wyoming": 3, "Arches": 1}, str(tiles()))
    P.click(HB); P.wait_for_timeout(200)
    check("only Visible: the rest", tiles() == {"Wyoming": 3, "Arches": 2}, str(tiles()))
    P.click(HB); P.wait_for_timeout(200)
    check("both: everything but the near-duplicates", tiles() == {"Wyoming": 4, "Arches": 3}, str(tiles()))
    P.click(VB); P.wait_for_timeout(200)
    P.click(".fold:has-text('Wyoming')"); P.wait_for_timeout(200)
    check("inside a folder it stays on Hidden", names(P) == TRIO and P.inner_text("#crumbn") == "3 photos",
          P.inner_text("#crumbn"))
    card(P, COPIES[0]).locator(".hidebox").click(); P.wait_for_timeout(200)
    check("unticking takes the whole group out, and the page says why it is empty",
          not names(P) and "Nothing is hidden in this folder" in P.inner_text("#empty"))
    check("with a message", "No longer hidden:" in P.inner_text("#toast") and
          "2 near-duplicates" in P.inner_text("#toast"), P.inner_text("#toast"))
    P.click("#toast button"); P.wait_for_timeout(200)
    check("and an Undo", names(P) == TRIO and not P.is_visible("#empty"))
    P.click("#back"); P.wait_for_timeout(200)
    check("and back out again", tiles() == {"Wyoming": 3, "Arches": 1}, str(tiles()))
    P.click("#views [data-view='all']"); P.wait_for_timeout(200)
    card(P, "DSC_0004.JPG").locator(".folder").click(); P.wait_for_timeout(200)
    check("a folder name on a card keeps the choice", names(P) == {"DSC_0004.JPG"}, str(names(P)))
    P.reload(); P.wait_for_timeout(400)
    check("the report always reopens on Visible", P.evaluate("seeVisible && !seeHidden"))
    P.evaluate("HIDES.clear(); persist(); apply()"); P.click("#views [data-view='all']")
    P.reload(); P.wait_for_timeout(400)
    check("one unhidden here stays so, though tags.json still has it", "DSC_0005.JPG" in names(P))

    print("\n--- saving from either report keeps everything hidden")
    card(P, KEEPER).locator(".hidebox").click(); P.wait_for_timeout(150)
    with P.expect_download() as dl:
        P.click("#savetags")
    saved = json.loads(Path(dl.value.path()).read_text(encoding="utf-8"))
    check("the box is saved in the list", saved.get("hidden_photos") == [path[KEEPER]], str(saved))
    lost = str(LIB / "elsewhere" / "NOT_HERE.JPG")
    save_tags({**saved, "hidden_photos": [path[KEEPER], lost]})
    scout("--report-only"); scout("--report-only", "--strong-top")
    S = open_page("report_strong_top.html")
    check("the shortlist report hides the same photographs", not TRIO & names(S) and names(S))
    with S.expect_download() as dl:
        S.click("#savetags")
    again = json.loads(Path(dl.value.path()).read_text(encoding="utf-8"))
    check("and saving from it loses none, even one it does not show",
          {path[KEEPER], lost} == ps.hide_keys(again), str(again))
    S.evaluate("t => loadTags(t, 'tags.json')", json.dumps(again)); S.wait_for_timeout(200)
    check("nor does loading a file", S.evaluate("k => HIDES.has(k)", lost))
    S.evaluate("t => loadTags(t, 'old.json')", json.dumps({path["DSC_0004.JPG"]: ["Lake"]}))
    check("a file with tags and no list leaves the hidden photographs alone",
          S.evaluate("k => HIDES.has(k)", lost))
    S.click("#toast button")

    print("\n--- --omit-hidden")
    log = scout("--report-only", "--omit-hidden")
    html = (OUT / "report.html").read_text(encoding="utf-8")
    check("no hidden photograph is anywhere in the file",
          not any(n in html for n in TRIO) and "NOT_HERE" not in html and "DSC_0004" in html)
    check("and the run says their images are still in the folder", "images are still in" in log)
    O = open_page()
    check("no boxes, and no Visible and Hidden buttons", O.locator(".hidebox, #shows").count() == 0)
    check("everything else is there", names(O) == set(start) - TRIO, str(names(O)))
    O.click("#views [data-view='folders']"); O.wait_for_timeout(200)
    check("the folder view works too", O.locator(".fold").count() == 2)
    O.click("#views [data-view='all']")
    O.evaluate("HIDES.add('ticked before')")
    with O.expect_download() as dl:
        O.click("#savetags")
    check("saving tags from it in the same browser keeps the hidden list",
          "ticked before" in json.loads(Path(dl.value.path()).read_text(encoding="utf-8"))["hidden_photos"])
    scout("--report-only", "--strong-top", "--omit-hidden")
    check("the shortlist report can be made that way too",
          not any(n in (OUT / "report_strong_top.html").read_text(encoding="utf-8") for n in TRIO))
    keep = (OUT / "tags.json").read_text(encoding="utf-8")
    save_tags({}); log = scout("--report-only", "--omit-hidden")
    check("with nothing saved as hidden, it says it had nothing to leave out",
          "had nothing to leave out" in log)
    (OUT / "tags.json").write_text(keep, encoding="utf-8"); scout("--report-only")
    check("run without it, the boxes are back",
          'class="hidebox"' in (OUT / "report.html").read_text(encoding="utf-8"))

    print("\n--- on a phone")
    ph = br.new_context(viewport={"width": 390, "height": 844}, has_touch=True, is_mobile=True).new_page()
    ph.on("pageerror", lambda e: errors.append(str(e)))
    ph.goto((OUT / "report.html").as_uri()); ph.wait_for_timeout(300)
    ph.click("#views [data-view='all']"); ph.wait_for_timeout(300)
    check("the page does not slide sideways", ph.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"))
    ph.evaluate("HIDES.clear(); persist(); apply()"); ph.wait_for_timeout(100)
    tall = ph.eval_on_selector("header", "e => e.offsetHeight")
    ph.locator(".hidebox").first.tap(); ph.wait_for_timeout(200)
    check("the buttons do not make the menu any taller on a phone", ph.is_visible("#shows") and
          ph.eval_on_selector("header", "e => e.offsetHeight") <= tall + 2,
          f"{tall} -> {ph.eval_on_selector('header', 'e => e.offsetHeight')}")
    check("nor squeeze the folder picker", ph.locator("#folder").bounding_box()["width"] > 150,
          str(ph.locator("#folder").bounding_box()))
    tops = ph.eval_on_selector_all("#views, #shows, #zoom", "e => e.map(x => Math.round(x.getBoundingClientRect().top))")
    check("the buttons share a row on a phone", len(set(tops[:2])) == 1, str(tops))
    check("nor with the buttons showing", ph.evaluate(
        "document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1"))
    size = ph.locator(".card:not(.hidden) .hide").first.bounding_box()
    check("the hide box is big enough to tap", size["height"] >= 24 and size["width"] >= 24, str(size))
    check("no page errors anywhere", not errors, "; ".join(errors[:3]))
    br.close()

finish()

#!/usr/bin/env python3
"""Two browsers on one track, in the production shape: the page from one origin (the site), the API
on another (CORS). CI runs it with Playwright's Chromium:

    python tests/browser_hosted.py --page http://127.0.0.1:8000/ --api http://127.0.0.1:8767

Each person's edit shows up on the other's page within a few seconds, nothing has a Save button,
and the service's export offers the result to the corpus. The suspect strip, Next suspect, the beat
grid and the expected-hit markers work (a clicked marker becomes a label on both pages; markers are never saved),
reviewer notes sync between pages and are published with the labels, marking the track reviewed is
all or nothing and opens a box for a whole-track note, section markers are added (M, Shift+M, a
double-click, the button), typed, dragged by bars, deleted, undone and marked reviewed with the real
mouse and keyboard and sync and publish, seed section markers show hollow and are used (a click, a drag,
Use seeds), retyped and deleted with the real mouse and never reach the state unused, and the page still
works against an API that doesn't send the suspect map, notes, section markers or seeds yet.
Fails on any page error.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request

from playwright.sync_api import sync_playwright

HELP_SEEN = "drumReviewer.helpSeen.v1"


def check(cond: bool, what: str) -> None:
    print(("ok   " if cond else "FAIL ") + what, flush=True)
    if not cond:
        sys.exit(1)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--page", required=True)
    ap.add_argument("--api", required=True)
    args = ap.parse_args()
    deadline = time.monotonic() + 180  # the server clones the corpus before it listens
    while True:
        try:
            with urllib.request.urlopen(args.api + "/api/tracks", timeout=10) as r:
                tracks = json.loads(r.read())["tracks"]
            break
        except OSError:
            if time.monotonic() > deadline:
                check(False, "the API answered within 180 s")
            time.sleep(2)
    # A track with no human file, else an untouched draft: since the reviewer's autosave every corpus
    # track has a human file, most of them drafts nobody has reviewed.
    stem = next((t["stem"] for t in tracks if not t["has_human"]), None) or next(
        t["stem"] for t in tracks if not t["complete"] and not t["reviewed_share"])

    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()

        def person(name: str, old_api: bool = False):
            ctx = browser.new_context()
            ctx.add_init_script(f"localStorage.setItem({HELP_SEEN!r}, '1');")
            if old_api:  # an API from before the suspect map and notes: /api/track and /api/tracks without them
                def strip(route):
                    r = route.fetch()
                    body = r.json()
                    body.pop("suspect", None)
                    body.pop("grid", None)  # the drawn grid came after the suspect map's
                    body.pop("notes", None)
                    body.pop("sections", None)
                    body.pop("sections_reviewed", None)
                    body.pop("section_seeds", None)
                    body.pop("minor_seeds", None)
                    for o in body.get("onsets", []):
                        o.pop("minor", None)
                    for t in body.get("tracks", []):
                        t.pop("suspect_s", None)
                        t.pop("suspect_left", None)
                        t.pop("sections", None)
                        t.pop("sections_reviewed", None)
                        t.pop("section_seeds", None)
                    route.fulfill(response=r, json=body)
                ctx.route(lambda url: "/api/track?" in url or url.endswith("/api/tracks"), strip)
            page = ctx.new_page()
            page.on("dialog", lambda d: d.accept())  # "Delete this note for everyone?"
            page.on("pageerror", lambda e: errors.append(f"{name}: {e}"))
            page.on("console", lambda m: m.type == "error" and not m.text.startswith(
                "Failed to load resource: the server responded with a status of 4") and errors.append(f"{name}: {m.text}"))
            page.goto(f"{args.page}#{stem}")
            page.wait_for_function("typeof S !== 'undefined' && S.meta !== null && S.duration > 0", timeout=120000)
            return page

        a, b = person("A"), person("B")
        check(a.locator("#btn-save").count() == 0, "there's no Save button")
        n0 = a.evaluate("S.onsets.length")
        check(b.evaluate("S.onsets.length") == n0, f"both pages show the same {n0} hits")

        a.evaluate("edit(() => { S.onsets.push({ id: newId(), time: 1.2345, type: 'snare' }); })")
        a.wait_for_function("!syncPending() && /saved/.test(document.getElementById('status').textContent)", timeout=15000)
        check(True, "A's added hit saves by itself")
        b.wait_for_function(f"S.onsets.length === {n0 + 1}", timeout=15000)
        check(True, "B sees A's hit within seconds")

        victim = b.evaluate("S.onsets[0].id")
        b.evaluate(f"edit(() => {{ S.onsets = S.onsets.filter(o => o.id !== {json.dumps(victim)}); }})")
        a.wait_for_function(f"!S.onsets.some(o => o.id === {json.dumps(victim)})", timeout=15000)
        check(True, "A sees B's delete within seconds")
        b.evaluate("edit(() => addRange(0, 5))")
        a.wait_for_function("S.reviewed.length && S.reviewed[0][1] >= 4.99", timeout=15000)
        check(True, "A sees B mark a range reviewed")
        check(a.evaluate("S.onsets.length") == b.evaluate("S.onsets.length") == n0, "the two pages agree")

        # --- the suspect map (the corpus's edm/drums_suspect/, schema 2)
        nbars = a.evaluate("susBars().length")
        check(nbars > 0 and a.evaluate("expHits().length") > 0, f"the track has {nbars} suspect bars and expected hits")
        check(a.locator("#btn-suspect").is_visible(), "there's a visible Next suspect button")
        a.click("#btn-suspect")
        bar = a.evaluate("susBars().find(b => Math.abs(b.start - S.cursor) < 1e-6) || null")
        check(bar is not None, "Next suspect jumps to a suspect bar")
        check(a.evaluate("S.view.start <= S.cursor && S.cursor < S.view.start + S.view.dur"), "and shows it")
        a.mouse.move(0, 0)
        box = a.locator("#overlay").bounding_box()
        why = a.evaluate(f"suspectWhy(susBars().find(b => b.start === {bar['start']}))")
        check(why.startswith("Check ") and len(why) > 15, f"its reason in plain words: {why!r}")
        grid = a.evaluate("S.meta.suspect.grid")
        check(grid and grid["beat_s"] > 0 and a.evaluate("gridOf() !== null && gridLines(gridOf(), S.view.start, S.view.start + S.view.dur).length > 0"),
              f"the track's beat grid is drawn ({grid and grid['bpm']} BPM)")
        # (A hit put between lines, as the playhead or a nudge puts one: whether the mouse snaps depends on how far
        # it is on screen, which browser_grid.py's snapping checks cover.)
        pt = a.evaluate("(() => { const g = S.meta.suspect.grid, st = g.beat_s / 4, t = g.origin_s + 40.4 * st,"
                        " p = place(t, 'snare', 'line'), k = Math.round((p.time - g.origin_s) / st);"
                        " return { k, off: Math.abs(p.time - (g.origin_s + k * st)), how: p.how }; })()")
        check(pt["k"] == 40 and pt["off"] <= 0.0151,
              f"a hit put between grid lines lands on the nearest 16th (or the attack within 15 ms of it): {pt}")
        nbr = a.evaluate("breakHits().length")
        check(nbr > 0 and a.evaluate("breakLabels().length") > 0, f"the track's pattern breaks are ringed ({nbr} flagged)")
        a.focus("#overlay")
        a.keyboard.press("p")
        check(a.evaluate("S.sel.size === 1 && !!breakAt(S.onsets.find(o => S.sel.has(o.id)))"),
              "P selects a snare that breaks the pattern")
        a.evaluate("S.sel.clear(); drawAll()")
        a.keyboard.press("g")
        check(a.evaluate("gridOf() === null"), "G hides the grid")
        a.keyboard.press("g")
        check(a.evaluate("gridOf() !== null"), "and shows it again")

        check(a.evaluate("!isComplete() && document.getElementById('btn-track-review').textContent === 'Mark track reviewed'"),
              "a range reviewed by the old per-screen marking doesn't count: the track isn't reviewed")

        # An expected-hit marker becomes a real label with one click, on both pages.
        ex = a.evaluate("(() => { const e = expHits().find(e => expShown(e)); return e ? { ...e } : null; })()")
        check(ex is not None, "an expected-hit marker is shown")
        a.evaluate(f"setView({ex['time']} - 0.5, 1)")
        x = box["x"] + a.evaluate(f"t2x({ex['time']})")
        y = box["y"] + a.evaluate(f"LANE[{json.dumps(ex['type'])}].y + 16")
        n1 = a.evaluate("S.onsets.length")
        a.mouse.click(x, y)
        near = f"S.onsets.some(o => o.type === {json.dumps(ex['type'])} && Math.abs(o.time - {ex['time']}) <= 0.03)"
        check(a.evaluate(f"S.onsets.length === {n1 + 1} && {near}"), f"clicking the {ex['type']} marker at {ex['time']} s adds a label")
        check(not a.evaluate(f"expShown(expHits().find(e => e.time === {ex['time']} && e.type === {json.dumps(ex['type'])}))"),
              "and the marker hides")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function(near, timeout=15000)
        check(True, "B sees the label within seconds")
        n_final = a.evaluate("S.onsets.length")

        # Selecting a section longer than the screen: Shift+click extends the region from its start, off-screen.
        a.evaluate("S.region = [10, 12]; S.regionAnchor = 10; S.sel.clear(); setView(18, 6)")
        a.keyboard.down("Shift")
        a.mouse.click(box["x"] + a.evaluate("t2x(20)"), box["y"] + a.evaluate("LANE.ruler.y + 9"))
        a.keyboard.up("Shift")
        # Selections snap to the toolbar's grid (1/16 by default): the ends are the 16ths nearest 10 s and the click.
        snapped = "(t) => { const g = trackGrid(), st = g.beat_s / 4; return g.origin_s + Math.round((t - g.origin_s) / st) * st; }"
        check(a.evaluate(f"(() => {{ const q = {snapped}; return Math.abs(S.region[0] - q(10)) < 1e-6"
                         f" && Math.abs(S.region[1] - q(20)) < 1e-6; }})()"),
              f"Shift+click extends a region whose start is off screen: {a.evaluate('S.region')}")
        # A stale anchor (a region set without one, e.g. by a note jump) never wins over the region's own start.
        a.evaluate("S.region = [50, 60]; S.regionAnchor = 10; S.sel.clear(); setView(66, 6)")
        a.keyboard.down("Shift")
        a.mouse.click(box["x"] + a.evaluate("t2x(70)"), box["y"] + a.evaluate("LANE.ruler.y + 9"))
        a.keyboard.up("Shift")
        check(a.evaluate(f"(() => {{ const q = {snapped}; return Math.abs(S.region[0] - q(50)) < 1e-6"
                         f" && Math.abs(S.region[1] - q(70)) < 1e-6; }})()"),
              f"Shift+click ignores a stale anchor: {a.evaluate('S.region')}")
        a.evaluate("S.region = null; S.regionAnchor = null; S.sel.clear(); drawAll()")
        st = a.evaluate("snapAllToGrid(true)")
        half_slot_ms = a.evaluate("1000 * S.meta.suspect.grid.beat_s / 8")
        check(st["hits"] == a.evaluate("S.onsets.length") and st["max_ms"] <= half_slot_ms + 15.1,
              f"snapping the track to the grid moves each hit at most half a 16th plus the attack window: {st}")

        # Copy and paste, through the real keys and mouse. The cursor is the paste point: Ctrl+C leaves it at the
        # end of the copied bar, each Ctrl+V pastes there and leaves it at the end of the paste, a click (on a hit
        # too) moves it, undo puts it back. Labels are compared whole (type and time), never just counted.
        # At the server's precision (state.py stores times rounded to 4 decimals), so pages compare equal.
        snap = "(() => S.onsets.map(o => o.type + '@' + (Math.round(o.time * 1e4) / 1e4).toFixed(4)).sort().join('|'))()"
        geo = a.evaluate("""(() => { const g = trackGrid(), beat = g.beat_s, bar = beat * g.slots_per_bar / 4;
            const k = Math.max(1, Math.ceil((S.duration * 0.25 - g.origin_s) / bar));
            return { a0: g.origin_s + k * bar, beat, bar, half: beat / 8 }; })()""")
        a0, bar, beat, half = geo["a0"], geo["bar"], geo["beat"], geo["half"]
        placed = """(t0, ty) => { const src = S.onsets.filter(o => (!ty || o.type === ty) && o.time >= %(a0)r - %(h)r && o.time < %(a0)r + %(bar)r - %(h)r);
            const got = S.onsets.filter(o => (!ty || o.type === ty) && o.time >= t0 - %(h)r && o.time < t0 + %(bar)r - %(h)r); let worst = 0;
            for (const x of src) worst = Math.max(worst, got.filter(o => o.type === x.type).reduce((b, o) => Math.min(b, Math.abs(o.time - (t0 + x.time - %(a0)r))), Infinity));
            return { n: got.length, want: src.length, worst }; }""" % {"a0": a0, "bar": bar, "h": half}

        def near(x: float, y: float) -> bool:
            return abs(x - y) < 1e-6

        s0 = a.evaluate(snap)
        a.evaluate(f"S.region = [{a0 + 0.1 * beat}, {a0 + bar - 0.1 * beat}]; S.regionLane = null; S.sel.clear(); drawAll()")  # a ruler selection: both drums
        a.focus("#overlay")
        a.keyboard.press("Control+c")
        st = a.evaluate("({ region: S.region, cursor: S.cursor, len: S.clip && S.clip.len })")
        check(near(st["region"][0], a0) and near(st["region"][1], a0 + bar) and near(st["cursor"], a0 + bar) and near(st["len"], bar),
              f"Ctrl+C copies the selection snapped to the 1/16 grid and leaves the cursor at its end: {st}")
        a.keyboard.press("Control+v")
        p1 = a.evaluate(f"({placed})({a0 + bar})")
        check(p1["n"] == p1["want"] > 0 and p1["worst"] <= 0.0151 and near(a.evaluate("S.cursor"), a0 + 2 * bar),
              f"Ctrl+V right after it duplicates the bar behind itself ({p1}) and moves the cursor on")
        s1 = a.evaluate(snap)
        a.keyboard.press("Control+v")
        p2 = a.evaluate(f"({placed})({a0 + 2 * bar})")
        check(p2["n"] == p2["want"] and p2["worst"] <= 0.0151, f"Ctrl+V again carries on into the next bar: {p2}")
        s2 = a.evaluate(snap)
        a.keyboard.press("Control+z")
        check(a.evaluate(snap) == s1 and near(a.evaluate("S.cursor"), a0 + 2 * bar),
              "Ctrl+Z takes the last paste back exactly and puts the cursor back")
        a.keyboard.press("Control+v")
        check(a.evaluate(snap) == s2, "so Ctrl+V after the undo pastes that same bar again")
        # Placing the marker on a hit, the natural click (bars start with a kick), pastes there.
        h = a.evaluate(f"(() => {{ const o = S.onsets.find(o => o.time > {a0 + 6 * bar}); return {{ time: o.time, type: o.type }}; }})()")
        a.evaluate(f"setView({h['time']} - 1, 4)")
        a.mouse.click(box["x"] + a.evaluate(f"t2x({h['time']})"), box["y"] + a.evaluate(f"LANE[{json.dumps(h['type'])}].y + 16"))
        tgt = a.evaluate(f"(() => {{ const g = trackGrid(), st = g.beat_s / 4; return g.origin_s + Math.round(({h['time']} - g.origin_s) / st) * st; }})()")
        a.keyboard.press("Control+v")
        rg = a.evaluate("S.region")
        check(near(rg[0], tgt) and near(rg[1], tgt + bar), f"a click on a hit places the cursor and Ctrl+V pastes at its 16th: {rg} vs {tgt}")
        a.wait_for_function("!syncPending()", timeout=15000)
        s_end = a.evaluate(snap)
        b.wait_for_function(f"{snap} === {json.dumps(s_end)}", timeout=15000)
        check(True, "B sees exactly the pasted labels within seconds")
        for _ in range(3):
            a.keyboard.press("Control+z")
        check(a.evaluate(snap) == s0, "three Ctrl+Z restore the labels exactly as they were before the pastes")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function(f"{snap} === {json.dumps(s0)}", timeout=15000)
        check(True, "and B sees the undo")
        a.evaluate("S.region = null; S.sel.clear(); drawAll()")
        # What's selected is what's copied: a section dragged in one drum's lane copies and pastes that drum
        # only, and the other drum's labels at the paste are left exactly as they were.
        for lane, other in (("snare", "kick"), ("kick", "snare")):
            a.evaluate(f"setView({a0 - 0.5 * beat}, {bar + beat})")  # each paste scrolls the view to itself
            ly = box["y"] + a.evaluate(f"LANE.{lane}.y + LANE.{lane}.h / 2")
            a.keyboard.down("Alt")
            a.mouse.move(box["x"] + a.evaluate(f"t2x({a0 + 0.1 * beat})"), ly)
            a.mouse.down()
            a.mouse.move(box["x"] + a.evaluate(f"t2x({a0 + bar - 0.1 * beat})"), ly, steps=8)
            a.mouse.up()
            a.keyboard.up("Alt")
            sel = a.evaluate("({ lane: S.regionLane, types: [...new Set(selected().map(o => o.type))] })")
            check(sel["lane"] == lane and sel["types"] in ([lane], []), f"an Alt+drag in the {lane} lane selects {lane}s only: {sel}")
            a.keyboard.press("Control+c")
            clip = a.evaluate("({ only: S.clip.only, types: [...new Set(S.clip.hits.map(h => h.type))] })")
            check(clip["only"] == lane and clip["types"] in ([lane], []), f"Ctrl+C copies the {lane}s only: {clip}")
            t9 = a0 + 11 * bar
            oth = f"S.onsets.filter(o => o.type === '{other}' && o.time >= {t9 - half} && o.time < {t9 + bar - half}).map(o => o.time).sort((x, y) => x - y)"
            o_before = a.evaluate(oth)
            a.evaluate(f"S.region = null; S.regionLane = null; S.cursor = {t9}; drawAll()")
            a.keyboard.press("Control+v")
            lp = a.evaluate(f"({placed})({t9}, '{lane}')")
            check(lp["n"] == lp["want"] and lp["worst"] <= 0.0151 and a.evaluate(oth) == o_before,
                  f"so Ctrl+V replaces only the {lane}s ({lp}) and leaves the {len(o_before)} {other}s alone")
            a.keyboard.press("Control+z")
        check(a.evaluate(snap) == s0, "and Ctrl+Z takes both one-drum pastes back")
        a.evaluate("S.region = null; S.regionLane = null; S.sel.clear(); drawAll()")

        # Minor hits (the owner's flag: real, but don't-care in scoring). Q on the selected hits marks them minor
        # (drawn hollow), B sees it, copy and paste carry it, undo takes it back and redo puts it back. Two stay
        # minor for the export check at the end.
        minors = "(() => S.onsets.filter(o => o.minor).map(o => o.type + '@' + (Math.round(o.time * 1e4) / 1e4).toFixed(4)).sort().join('|'))()"
        check(a.evaluate(minors) == "", "no hit is minor to start with")
        in_bar = f"S.onsets.filter(o => o.time >= {a0 - half} && o.time < {a0 + bar - half})"
        pair = a.evaluate(f"{in_bar}.slice(0, 2).map(o => o.id)")
        other = a.evaluate(f"({in_bar}.find((o, i) => i >= 2) || {{}}).id || null")
        check(len(pair) == 2 and other is not None, f"the bar at {a0:.3f} s has hits to mark: {pair}, {other}")
        a.evaluate(f"setView({a0 - 0.5 * beat}, {bar + beat}); S.sel = new Set({json.dumps(pair)}); drawAll()")
        a.focus("#overlay")
        a.keyboard.press("q")
        check(a.evaluate(f"{json.dumps(pair)}.every(id => S.onsets.find(o => o.id === id).minor === true)")
              and a.evaluate(f"!S.onsets.find(o => o.id === {json.dumps(other)}).minor"), "Q marks the selected hits minor, only them")
        check("2 minor" in a.inner_text("#counts"), "the header counts them")
        a.evaluate("S.sel.clear(); drawAll()")
        # Drawn hollow: inside the head of a minor hit is the lane's dark background; inside an ordinary one, its colour.
        head = """(id) => { const o = S.onsets.find(x => x.id === id), L = LANE[o.type];
            const d = cvMain.getContext('2d').getImageData(Math.round((t2x(o.time) + 0.5 + 2) * DPR), Math.round((L.y + 14) * DPR), 1, 1).data;
            return d[0] + d[1] + d[2]; }"""
        lum_minor, lum_plain = a.evaluate(f"({head})({json.dumps(pair[0])})"), a.evaluate(f"({head})({json.dumps(other)})")
        check(lum_minor < 120 < lum_plain, f"a minor hit is drawn hollow, an ordinary one filled ({lum_minor} vs {lum_plain})")
        hx = a.evaluate(f"t2x(S.onsets.find(o => o.id === {json.dumps(pair[0])}).time)")
        hty = a.evaluate(f"S.onsets.find(o => o.id === {json.dumps(pair[0])}).type")
        a.mouse.click(box["x"] + hx, box["y"] + a.evaluate(f"LANE[{json.dumps(hty)}].y + 16"))
        check(a.evaluate(f"S.sel.size === 1 && S.sel.has({json.dumps(pair[0])})"), "a minor hit is still clicked and selected like any other")
        a.evaluate("S.sel.clear(); drawAll()")
        a.wait_for_function("!syncPending()", timeout=15000)
        m1 = a.evaluate(minors)
        b.wait_for_function(f"{minors} === {json.dumps(m1)}", timeout=15000)
        check(True, f"B sees the two minor hits within seconds ({m1})")
        # Copy the bar and paste it behind itself: the pasted copies of the minor hits are minor.
        a.evaluate(f"S.region = [{a0 + 0.1 * beat}, {a0 + bar - 0.1 * beat}]; S.regionLane = null; S.sel.clear(); drawAll()")
        a.keyboard.press("Control+c")
        check("2 minor" in a.evaluate("clipText(S.clip)"), f"the copy holds the minor hits: {a.evaluate('clipText(S.clip)')}")
        a.keyboard.press("Control+v")
        pasted = a.evaluate(f"S.onsets.filter(o => o.time >= {a0 + bar - half} && o.time < {a0 + 2 * bar - half} && o.minor).length")
        check(pasted == 2, f"Ctrl+V pastes them minor ({pasted} minor in the pasted bar)")
        a.wait_for_function("!syncPending()", timeout=15000)
        m2 = a.evaluate(minors)
        b.wait_for_function(f"{minors} === {json.dumps(m2)}", timeout=15000)
        check(True, "and B sees the pasted minor hits")
        a.keyboard.press("Control+z")
        check(a.evaluate(minors) == m1, "Ctrl+Z takes the paste back")
        a.evaluate(f"S.sel = new Set({json.dumps(pair)}); drawAll()")
        a.keyboard.press("q")
        check(a.evaluate(minors) == "", "Q on hits that are all minor takes the mark back")
        a.keyboard.press("Control+z")
        check(a.evaluate(minors) == m1, "Ctrl+Z puts it back")
        a.keyboard.press("Control+Shift+z")
        check(a.evaluate(minors) == "", "Ctrl+Shift+Z takes it off again")
        a.keyboard.press("Control+z")
        a.evaluate("S.region = null; S.sel.clear(); drawAll()")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function(f"{minors} === {json.dumps(m1)}", timeout=15000)
        check(a.evaluate(snap) == s0, "the hits are as they were before, two of them minor, and B agrees")
        # Minor candidates (the corpus's edm/minor_seeds/): a ring on the label; Shift+Q selects the next one.
        if a.evaluate("!!minorSeedData()"):
            n_c = a.evaluate("minorSeedsShown().length")
            if n_c:
                a.evaluate("S.cursor = 0")
                a.keyboard.press("Shift+Q")
                check(a.evaluate("S.sel.size === 1 && !!minorSeedAt(selected()[0])"), f"Shift+Q selects a minor candidate ({n_c} shown)")
                a.keyboard.press("q")
                check(a.evaluate("minorSeedsShown().length") == n_c - 1, "Q marks it minor and its ring goes")
                a.keyboard.press("Control+z")
                check(a.evaluate("minorSeedsShown().length") == n_c, "Ctrl+Z brings it back")
                a.evaluate("S.sel.clear(); drawAll()")
            print(f"     ({n_c} minor candidates on this track)", flush=True)
        # The header's counts grew ("2 minor"), and it stays one row: the lanes haven't moved.
        y0, box = box["y"], a.locator("#overlay").bounding_box()
        check(box["y"] == y0, f"the lanes stay put when the header's counts grow ({box['y']} vs {y0})")

        # The grid menu: a finer grid or triplets move where a hit snaps, and Shift+double-click places a hit
        # exactly where it's clicked (the odd kick off the grid). Attack snap off, so the grid alone decides.
        a.evaluate("document.getElementById('snap-add').checked = false")
        for div in ("32", "12", "24", "16"):
            a.select_option("#grid-div", div)
            got = a.evaluate(f"""(() => {{ const g = S.meta.suspect.grid, st = g.beat_s * 4 / {div}, t = {a0} + 1.37 * st;
                return {{ step: hitGrid().step, want: st, line: lineAt(hitGrid(), t), near: {a0} + st }}; }})()""")
            check(near(got["step"], got["want"]) and near(got["line"], got["near"]), f"grid 1/{div}: a hit snaps to the nearest 1/{div} line: {got}")
        a.select_option("#grid-div", "32")
        tq = a0 + 4 * bar + 3 * beat / 8  # an odd 32nd
        a.evaluate(f"setView({tq} - 1, 2)")
        ky = box["y"] + a.evaluate("LANE.kick.y + LANE.kick.h / 2")
        n0 = a.evaluate("S.onsets.length")
        a.mouse.move(box["x"] + a.evaluate(f"t2x({tq + 0.004})"), ky)
        a.keyboard.press("k")
        k32 = a.evaluate("S.onsets.find(o => S.sel.has(o.id)).time")
        check(abs(k32 - tq) < 1e-4, f"K on the 1/32 grid lands on the 32nd: {k32} vs {tq}")
        a.select_option("#grid-div", "16")
        tf = a0 + 5 * bar + 0.0137 * bar  # off every grid
        a.evaluate(f"setView({tf} - 1, 2)")
        a.keyboard.down("Shift")
        a.mouse.dblclick(box["x"] + a.evaluate(f"t2x({tf})"), ky)
        a.keyboard.up("Shift")
        kf = a.evaluate("S.onsets.find(o => S.sel.has(o.id))")
        px_s = a.evaluate("S.view.dur / W")
        check(kf["type"] == "kick" and abs(kf["time"] - tf) <= 1.5 * px_s and a.evaluate("S.onsets.length") == n0 + 2,
              f"Shift+double-click adds a kick exactly where it's clicked, off the 1/16 grid: {kf} vs {tf}")
        a.keyboard.press("Control+z")
        a.keyboard.press("Control+z")
        a.evaluate("document.getElementById('snap-add').checked = true")
        check(a.evaluate(snap) == s0, "and Ctrl+Z takes both back")

        # Selections snap to the toolbar's grid too, with the real mouse on the ruler: in 16ths by default, in
        # triplets on a triplet grid, not at all with the grid off. A drag shorter than half a step is the step.
        ry = box["y"] + a.evaluate("LANE.ruler.y + 9")

        def ruler_drag(t0: float, t1: float) -> list[float]:
            a.mouse.move(box["x"] + a.evaluate(f"t2x({t0})"), ry)
            a.mouse.down()
            a.mouse.move(box["x"] + a.evaluate(f"t2x({t1})"), ry, steps=8)
            a.mouse.up()
            if a.evaluate("S.region") is None:  # say what took the press, to tell a moved page from a broken drag
                print("     ruler drag made no region; under the press:", a.evaluate(
                    f"(() => {{ const e = document.elementFromPoint({box['x'] + a.evaluate(f't2x({t0})')}, {ry}); "
                    "return e && (e.id || e.tagName); })()"), a.evaluate("S.secSel"), flush=True)
            return a.evaluate("S.region")

        def span_text() -> str:
            return a.evaluate("beatsText(S.region[1] - S.region[0])")

        b0 = a0 + 13 * bar
        a.evaluate(f"setView({b0 - 0.25 * beat}, {2 * beat})")
        s16 = beat / 4
        rg = ruler_drag(b0 + 1.3 * s16, b0 + 6.2 * s16)
        check(near(rg[0], b0 + s16) and near(rg[1], b0 + 6 * s16) and span_text() == "5 sixteenths",
              f"a ruler drag on the 1/16 grid selects whole 16ths, not beats: {rg}, {span_text()}")
        rg = ruler_drag(b0 + 1.1 * s16, b0 + 2.4 * s16)
        check(near(rg[0], b0 + s16) and near(rg[1], b0 + 2 * s16) and span_text() == "1 sixteenth",
              f"a drag under half a beat stays one 16th, not the beat it's in: {rg}")
        rg = ruler_drag(b0 + 2.1 * s16, b0 + 2.35 * s16)
        check(near(rg[0], b0 + 2 * s16) and near(rg[1], b0 + 3 * s16),
              f"a drag shorter than half a 16th is the 16th it's in: {rg}")
        a.select_option("#grid-div", "12")
        s12 = beat / 3
        rg = ruler_drag(b0 + 1.2 * s12, b0 + 5.1 * s12)
        check(near(rg[0], b0 + s12) and near(rg[1], b0 + 5 * s12) and span_text() == "4 eighth-note triplets",
              f"on the 1/8 triplet grid a selection snaps to the triplets: {rg}, {span_text()}")
        a.select_option("#grid-div", "off")
        px_s = a.evaluate("S.view.dur / W")
        rg = ruler_drag(b0 + 0.37 * beat, b0 + 1.71 * beat)
        check(abs(rg[0] - (b0 + 0.37 * beat)) <= 1.5 * px_s and abs(rg[1] - (b0 + 1.71 * beat)) <= 1.5 * px_s
              and span_text().endswith(" s"), f"with the grid off a selection is exactly what's dragged: {rg}, {span_text()}")
        # Copy a 1/8-aligned span on the 1/8 grid, paste it at a cursor on the 1/16 grid: the paste starts on
        # that 16th and every hit keeps its exact offset in the span (attack snap off, so nothing else moves it).
        a.select_option("#grid-div", "8")
        a.evaluate("document.getElementById('snap-add').checked = false")
        s8 = beat / 2
        a.evaluate(f"setView({b0 - 0.25 * beat}, {bar + beat})")
        rg = ruler_drag(b0 + 1.2 * s8, b0 + 6.9 * s8)
        check(near(rg[0], b0 + s8) and near(rg[1], b0 + 7 * s8), f"a 1/8 grid selection: {rg}")
        a.keyboard.press("Control+c")
        c8 = a.evaluate("({ len: S.clip.len, h: S.clip.h, n: S.clip.hits.length })")
        check(near(c8["len"], 6 * s8) and near(c8["h"], s8 / 2), f"Ctrl+C copies the 1/8 span, early hits up to half an 8th: {c8}")
        a.select_option("#grid-div", "16")
        t16 = a0 + 15 * bar + 3 * s16
        a.evaluate(f"setView({t16 - beat}, {bar + 2 * beat})")
        a.mouse.click(box["x"] + a.evaluate(f"t2x({t16 + 0.3 * s16})"), ry)  # a ruler click: the cursor, no selection
        check(a.evaluate("S.region") is None, "a plain click on the ruler sets the cursor and selects nothing")
        a.keyboard.press("Control+v")
        src = a.evaluate(f"S.onsets.filter(o => o.time >= {b0 + s8 - s8 / 2} && o.time < {b0 + 7 * s8 - s8 / 2}).map(o => o.type + '@' + (o.time - {b0 + s8}).toFixed(6)).sort()")
        got = a.evaluate(f"S.onsets.filter(o => o.time >= {t16 - s8 / 2} && o.time < {t16 + 6 * s8 - s8 / 2}).map(o => o.type + '@' + (o.time - {t16}).toFixed(6)).sort()")
        rg = a.evaluate("S.region")
        check(near(rg[0], t16) and near(rg[1], t16 + 6 * s8) and got == src and len(src) == c8["n"],
              f"Ctrl+V pastes it on the cursor's 16th with each hit's offset kept exactly ({len(got)} hits): {rg} vs {t16}")
        a.keyboard.press("Control+z")
        a.evaluate("document.getElementById('snap-add').checked = true; S.region = null; S.regionLane = null; S.sel.clear(); drawAll()")
        check(a.evaluate(snap) == s0, "and Ctrl+Z takes the paste back")

        # Alt+drag starts a selection on a hit without moving the hit.
        h = a.evaluate(f"(() => {{ const o = S.onsets.find(o => o.time > {a0 + bar}); "
                       "return { id: o.id, time: o.time, type: o.type }; })()")
        a.evaluate(f"setView({h['time']} - 1, 4)")
        hx = box["x"] + a.evaluate(f"t2x({h['time']})")
        hy = box["y"] + a.evaluate(f"LANE[{json.dumps(h['type'])}].y + 16")
        a.keyboard.down("Alt")
        a.mouse.move(hx, hy)
        a.mouse.down()
        a.mouse.move(hx + 120, hy, steps=5)
        a.mouse.up()
        a.keyboard.up("Alt")
        alt = a.evaluate(f"({{ region: S.region, time: S.onsets.find(o => o.id === {json.dumps(h['id'])}).time }})")
        check(alt["region"] is not None and abs(alt["time"] - h["time"]) < 1e-9 and alt["region"][0] <= h["time"] + beat / 2 + 1e-6,
              f"Alt+drag on a hit makes a selection from there and leaves the hit where it was: {alt}")


        # --- section markers, with the real mouse and keyboard; B watches every change.
        # A marker lands on the nearest bar line of the track's grid; Shift places it exactly. Each step resets
        # the view first (an add or a paste can scroll it), and reads state only once the page shows it.
        # The sections' bar grid is the seed file's (the human labels'), else the suspect map's.
        b_len = a.evaluate("grid().bar")
        t_a = a.evaluate("(() => { const g = grid(); return lineAt(g, S.duration * 0.4, g.bar); })()")
        sec_y = box["y"] + a.evaluate("LANE.sec.y + LANE.sec.h / 2")
        box_b = b.locator("#overlay").bounding_box()
        sec_y_b = box_b["y"] + b.evaluate("LANE.sec.y + LANE.sec.h / 2")
        secs = "(() => S.sections.map(m => ({ id: m.id, time: m.time, type: m.type })))()"
        on_b = "(t, ty) => S.sections.some(m => Math.abs(m.time - t) < 1e-3 && m.type === ty)"

        def sx(page, t: float) -> float:
            return (box_b if page is b else box)["x"] + page.evaluate(f"t2x({t})")

        def at(page, t: float):
            return page.evaluate(f"(() => {{ const m = S.sections.find(m => Math.abs(m.time - {t}) < 1e-3); return m ? {{ id: m.id, time: m.time, type: m.type }} : null; }})()")

        # --- seed section markers (the corpus's edm/section_seeds/): hollow suggestions, never state, until
        # the owner uses one. A click makes one a marker typed as its seed, a drag puts it elsewhere, X deletes
        # it (its seed shows again), Use seeds takes them all, and marking the sections reviewed hides the rest.
        sd = a.evaluate("seedData()")
        check(sd is not None and len(sd["seeds"]) > 0 and sd["grid"] is not None,
              f"the track has seed section markers on the human labels' grid ({sd and len(sd['seeds'])} seeds)")
        seeds = sd["seeds"]
        n_seeds = len(seeds)
        check(a.evaluate("S.sections.length") == 0 and a.evaluate("seedsShown().length") == n_seeds,
              "no section markers yet: every seed is shown")
        check(a.locator("#btn-seeds").is_enabled() and a.inner_text("#btn-seeds") == f"Use {n_seeds} seed{'' if n_seeds == 1 else 's'}",
              f"Use seeds offers them all: {a.inner_text('#btn-seeds')!r}")
        a.wait_for_timeout(1500)
        check(not a.evaluate("syncPending()") and b.evaluate("S.sections.length") == 0, "seeds are never sent: B has no markers")
        on_seed = "(t, ty) => S.sections.some(m => Math.abs(m.time - t) < 1e-3 && m.type === ty)"
        sid = "(t) => (S.sections.find(m => Math.abs(m.time - t) < 1e-3) || {}).id || null"

        # One click on a seed: a marker of its type at its time, selected (its type picker shows); B sees it.
        s1 = seeds[0]
        a.keyboard.press("Escape")
        a.evaluate(f"setView({s1['time']} - 2, 8)")
        a.mouse.move(sx(a, s1["time"]) + 5, sec_y, steps=2)
        check(a.evaluate("S.hoverSeed !== null") and a.evaluate("cvOv.style.cursor") == "grab", "hovering a seed highlights it")
        a.mouse.click(sx(a, s1["time"]) + 5, sec_y)
        a.wait_for_function("S.sections.length === 1")
        check(a.evaluate(f"({on_seed})({s1['time']}, {json.dumps(s1['type'])})") and a.locator("#sec-pop").is_visible(),
              f"a click on a seed makes it a marker of its type ({s1['type']}), selected with its picker: {a.evaluate(secs)}")
        check(a.evaluate("seedsShown().length") == n_seeds - 1, "and that seed hides")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function(f"({on_seed})({s1['time']}, {json.dumps(s1['type'])})", timeout=15000)
        check(True, "B sees the used seed as a marker")
        # Retype it with its picker.
        new_ty = "build" if s1["type"] != "build" else "outro"
        a.locator("#sec-pop").get_by_role("button", name=new_ty, exact=True).click()
        a.wait_for_function(f"({on_seed})({s1['time']}, {json.dumps(new_ty)})")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function(f"({on_seed})({s1['time']}, {json.dumps(new_ty)})", timeout=15000)
        check(True, f"its picker retypes it {new_ty}, for B too")

        # A drag on a seed puts its marker where it's dropped, on the nearest bar line; the seed shows again.
        s2 = a.evaluate(f"""(() => {{ const b = grid().bar, ss = seedData().seeds;
            return ss.find(x => Math.abs(x.time - {s1['time']}) > 4 * b && x.time + 3 * b < S.duration
                                && !ss.some(y => y !== x && Math.abs(y.time - (x.time + 2 * b)) < 2 * b)) || null; }})()""")
        if s2 is not None:
            a.evaluate(f"setView({s2['time']} - 2 * {b_len}, 6 * {b_len})")
            x0 = sx(a, s2["time"]) + 5
            a.mouse.move(x0, sec_y, steps=2)
            a.mouse.down()
            a.mouse.move(x0 + (sx(a, s2["time"] + 2.3 * b_len) - sx(a, s2["time"])), sec_y, steps=8)
            a.mouse.up()
            a.wait_for_function("S.sections.length === 2 && S.drag === null")
            # The nearest bar line of the drawn grid to the drop: on an unreviewed track that's the automatic grid,
            # which needn't be the grid the seed file sits on (the labels' fit).
            g = a.evaluate("trackGrid()")
            drop = s2["time"] + 2.3 * b_len
            moved_t = round(g["origin_s"] + round((drop - g["origin_s"]) / b_len) * b_len, 4)
            check(a.evaluate(f"({on_seed})({moved_t}, {json.dumps(s2['type'])})")
                  and not a.evaluate(f"({on_seed})({s2['time']}, {json.dumps(s2['type'])})"),
                  f"dragging a seed puts its marker on the drawn grid's bar line nearest the drop: {a.evaluate(secs)} vs {moved_t}")
            check(a.evaluate(f"seedsShown().some(x => x.time === {s2['time']})"), "and the seed it came from shows again")
            a.wait_for_function("!syncPending()", timeout=15000)
            b.wait_for_function(f"({on_seed})({moved_t}, {json.dumps(s2['type'])})", timeout=15000)
            check(True, "B sees the dragged seed's marker")
        else:
            check(len(seeds) < 3, "a seed with room to drag it two bars (only missing on a track with under 3 seeds)")

        # X deletes a used seed's marker: the seed shows again, still only a suggestion.
        a.evaluate(f"setView({s1['time']} - 2, 8)")
        a.mouse.click(sx(a, s1["time"]) + 5, sec_y)
        check(a.evaluate(f"S.secSel === ({sid})({s1['time']})"), "a click on the used seed's marker selects it")
        n_before = a.evaluate("S.sections.length")
        a.keyboard.press("x")
        a.wait_for_function(f"S.sections.length === {n_before - 1}")
        check(a.evaluate(f"seedsShown().some(x => x.time === {s1['time']})") and "only a suggestion" in a.inner_text("#toast"),
              "X deletes it and its seed shows again, as a suggestion")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function(f"S.sections.length === {n_before - 1}", timeout=15000)
        check(True, "B sees the delete")

        # Use seeds: every seed still shown becomes a marker of its type, as one undoable edit.
        shown = a.evaluate("seedsShown().length")
        a.click("#btn-seeds")
        a.wait_for_function(f"S.sections.length === {n_before - 1 + shown}")
        check(all(a.evaluate(f"({on_seed})({x['time']}, {json.dumps(x['type'])})") for x in seeds),
              f"Use seeds puts a marker of its type on every seed ({n_seeds})")
        check(a.evaluate("seedsShown().length") == 0 and a.locator("#btn-seeds").is_disabled(), "no seeds left to show; the button is off")
        a.keyboard.press("Control+z")
        a.wait_for_function(f"S.sections.length === {n_before - 1}")
        check(a.evaluate("seedsShown().length") == shown, "Ctrl+Z takes them all back in one step")
        a.keyboard.press("Control+Shift+z")
        a.wait_for_function(f"S.sections.length === {n_before - 1 + shown}")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function(f"S.sections.length === {n_before - 1 + shown}", timeout=15000)
        check(True, "B sees every used seed")

        # Marking the sections reviewed hides the seeds (one deleted first, so one would show).
        a.evaluate(f"setView({seeds[-1]['time']} - 2, 8)")
        a.mouse.click(sx(a, seeds[-1]["time"]) + 5, sec_y)
        a.keyboard.press("x")
        a.wait_for_function("seedsShown().length === 1")
        a.click("#btn-sections-reviewed")
        a.wait_for_function("S.secReviewed === true")
        check(a.evaluate("seedsShown().length === 0") and a.locator("#btn-seeds").is_disabled(),
              "once the sections are marked reviewed, no seeds show")
        # The seeds were never state: the shared state holds exactly the markers the page shows.
        a.wait_for_function("!syncPending()", timeout=15000)
        st_secs = json.loads(urllib.request.urlopen(f"{args.api}/api/track?stem={stem}", timeout=10).read())["sections"]
        check(len(st_secs) == a.evaluate("S.sections.length") and all("why" not in m and "bar" not in m for m in st_secs),
              "the server holds the markers, none of the seeds' own fields")
        # Back to a clean track for the marker checks below, with the seeds hidden there.
        a.evaluate("edit(() => { S.sections = []; S.secReviewed = false; })")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function("S.sections.length === 0 && S.secReviewed === false", timeout=15000)
        for pg in (a, b):
            pg.evaluate("document.getElementById('show-seeds').checked = false; drawAll()")
        check(a.evaluate("seedsShown().length === 0"), "show seed section markers off hides them")

        check(a.evaluate("S.sections.length") == 0 and a.locator("#btn-section").is_enabled(), "the track starts with no section markers; Add section is on")
        a.keyboard.press("Escape")
        a.evaluate(f"setView({t_a} - 2, 8)")
        a.mouse.move(sx(a, t_a + 0.3 * b_len), sec_y, steps=2)
        a.focus("#overlay")
        a.keyboard.press("m")
        a.wait_for_function("S.sections.length === 1")
        m1 = a.evaluate(f"{secs}[0]")
        check(abs(m1["time"] - t_a) < 1e-3 and m1["type"] is None, f"M at the mouse adds a phrase marker on the nearest bar line: {m1} vs {t_a}")
        check(a.evaluate(f"S.secSel === {json.dumps(m1['id'])}") and a.locator("#sec-pop").is_visible(), "it's selected, with its type picker showing")
        a.locator("#sec-pop").get_by_role("button", name="drop", exact=True).click()
        a.wait_for_function(f"({on_b})({t_a}, 'drop') && S.secSel === null")
        check(not a.locator("#sec-pop").is_visible(), "picking drop types it and closes the picker")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function(f"({on_b})({t_a}, 'drop')", timeout=15000)
        check(True, "B sees the drop marker within seconds")

        # Add section (the button) puts one at the cursor, on the nearest bar: place the cursor with a click on the ruler.
        a.evaluate(f"setView({t_a} + 6 * {b_len}, 8)")
        a.mouse.click(sx(a, t_a + 8.4 * b_len), box["y"] + a.evaluate("LANE.ruler.y + 9"))
        check(abs(a.evaluate("S.cursor") - (t_a + 8.4 * b_len)) <= 2 * a.evaluate("S.view.dur / W"), "a click on the ruler places the cursor")
        a.click("#btn-section")
        a.wait_for_function("S.sections.length === 2")
        m2 = at(a, t_a + 8 * b_len)
        check(m2 is not None and m2["type"] is None, f"Add section puts a marker on the cursor's nearest bar: {a.evaluate(secs)}")
        a.locator("#sec-pop").get_by_role("button", name="breakdown", exact=True).click()
        a.wait_for_function(f"({on_b})({t_a} + 8 * {b_len}, 'breakdown')")
        check(True, "and its picker types it breakdown")

        # Shift+M: exactly at the mouse, off the bar lines.
        t_f = t_a + 4.37 * b_len
        a.evaluate(f"setView({t_a} + 2 * {b_len}, 8)")
        a.mouse.move(sx(a, t_f), sec_y, steps=2)
        a.keyboard.press("Shift+M")
        a.wait_for_function("S.sections.length === 3")
        px_s = a.evaluate("S.view.dur / W")
        mf = a.evaluate(f"S.sections.find(m => m.time > {t_a} + 4 * {b_len} && m.time < {t_a} + 5 * {b_len}) || null")
        check(mf is not None and abs(mf["time"] - t_f) <= 2 * px_s and mf["type"] is None,
              f"Shift+M adds a marker exactly at the mouse, off the bar lines: {mf} vs {t_f}")
        a.keyboard.press("Escape")

        # A double-click in the sections lane adds one on the nearest bar.
        a.evaluate(f"setView({t_a} + 10 * {b_len}, 8)")
        a.mouse.dblclick(sx(a, t_a + 12.3 * b_len), sec_y)
        a.wait_for_function("S.sections.length === 4")
        md = at(a, t_a + 12 * b_len)
        check(md is not None and md["type"] is None, f"a double-click in the sections lane adds a marker on the nearest bar: {a.evaluate(secs)}")

        # Drag it by bars, then with Shift freely. The grab is inside its flag; the view is reset before each drag.
        def drag(t_from: float, t_to: float, shift: bool = False) -> None:
            x0 = sx(a, t_from) + 5
            x1 = x0 + (sx(a, t_to) - sx(a, t_from))
            a.mouse.move(x0, sec_y, steps=2)
            if shift:
                a.keyboard.down("Shift")
            a.mouse.down()
            a.mouse.move(x1, sec_y, steps=8)
            a.mouse.up()
            if shift:
                a.keyboard.up("Shift")

        a.evaluate(f"setView({t_a} + 10 * {b_len}, 6 * {b_len})")
        drag(md["time"], t_a + 13.4 * b_len)
        a.wait_for_function(f"S.sections.some(m => m.id === {json.dumps(md['id'])} && Math.abs(m.time - ({t_a} + 13 * {b_len})) < 1e-3)")
        check(len(a.evaluate(secs)) == 4, "dragging a marker moves it to the nearest bar line (the same marker)")
        a.evaluate(f"setView({t_a} + 10 * {b_len}, 6 * {b_len})")
        t_s = t_a + 13.55 * b_len
        drag(t_a + 13 * b_len, t_s, shift=True)
        px_s = a.evaluate("S.view.dur / W")
        ms = a.evaluate(f"S.sections.find(m => m.id === {json.dumps(md['id'])})")
        check(abs(ms["time"] - t_s) <= 2 * px_s, f"Shift+drag moves it freely, off the bar lines: {ms} vs {t_s}")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function(f"S.sections.some(m => m.id === {json.dumps(md['id'])} && Math.abs(m.time - {ms['time']}) < 1e-3)", timeout=15000)
        check(True, "B sees the moved marker")
        # A drag onto another marker's spot puts it back: two markers never share one.
        a.evaluate(f"setView({t_a} + 3 * {b_len}, 7 * {b_len})")
        drag(mf["time"], t_a + 8.2 * b_len)
        a.wait_for_function("S.drag === null")
        check(abs(a.evaluate(f"S.sections.find(m => m.id === {json.dumps(mf['id'])}).time") - mf["time"]) < 1e-6
              and len(a.evaluate(secs)) == 4, "a drag onto another marker's bar puts the marker back")

        # Select by clicking its flag, then X deletes it; Ctrl+Z brings it back, Ctrl+Shift+Z deletes it again.
        a.evaluate(f"setView({t_a} + 10 * {b_len}, 6 * {b_len})")
        a.mouse.click(sx(a, ms["time"]) + 5, sec_y)
        check(a.evaluate(f"S.secSel === {json.dumps(md['id'])}") and a.locator("#sec-pop").is_visible(), "a click on a marker selects it and shows its picker")
        a.keyboard.press("x")
        a.wait_for_function("S.sections.length === 3")
        check(at(a, ms["time"]) is None, "X deletes the selected marker")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function("S.sections.length === 3", timeout=15000)
        check(True, "B sees the delete")
        a.keyboard.press("Control+z")
        a.wait_for_function(f"S.sections.some(m => m.id === {json.dumps(md['id'])} && Math.abs(m.time - {ms['time']}) < 1e-3)")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function(f"S.sections.some(m => Math.abs(m.time - {ms['time']}) < 1e-3)", timeout=15000)
        check(True, "Ctrl+Z brings the marker back, for B too")
        a.keyboard.press("Control+Shift+z")
        a.wait_for_function("S.sections.length === 3")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function("S.sections.length === 3", timeout=15000)
        check(True, "Ctrl+Shift+Z deletes it again, for B too")
        # Undo covers a type change.
        a.evaluate(f"setView({t_a} + 6 * {b_len}, 6 * {b_len})")
        a.mouse.click(sx(a, t_a + 8 * b_len) + 5, sec_y)
        a.locator("#sec-pop").get_by_role("button", name="outro", exact=True).click()
        a.wait_for_function(f"({on_b})({t_a} + 8 * {b_len}, 'outro')")
        a.keyboard.press("Control+z")
        a.wait_for_function(f"({on_b})({t_a} + 8 * {b_len}, 'breakdown')")
        check(True, "Ctrl+Z takes a type change back")

        # B changes a type on its own page with its own mouse; A sees it.
        b.evaluate(f"setView({t_a} - 2, 8)")
        b.mouse.click(sx(b, t_a) + 5, sec_y_b)
        b.locator("#sec-pop").get_by_role("button", name="intro", exact=True).click()
        b.wait_for_function(f"({on_b})({t_a}, 'intro')")
        b.wait_for_function("!syncPending()", timeout=15000)
        a.wait_for_function(f"({on_b})({t_a}, 'intro')", timeout=15000)
        check(True, "B retypes the drop marker intro and A sees it")

        # Mark sections reviewed: a toggle, undoable, separate from the drums' reviewed mark.
        check(a.inner_text("#btn-sections-reviewed") == "Mark sections reviewed", "sections start not reviewed")
        a.click("#btn-sections-reviewed")
        a.wait_for_function("S.secReviewed === true")
        check(a.inner_text("#btn-sections-reviewed") == "✓ Sections reviewed" and not a.evaluate("isComplete()"),
              "Mark sections reviewed marks them (the drums stay as they were)")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function("S.secReviewed === true", timeout=15000)
        check(b.inner_text("#btn-sections-reviewed") == "✓ Sections reviewed", "B sees the sections reviewed")
        a.keyboard.press("Control+z")
        a.wait_for_function("S.secReviewed === false")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function("S.secReviewed === false", timeout=15000)
        check(True, "Ctrl+Z takes the mark off, for B too")
        a.click("#btn-sections-reviewed")
        a.wait_for_function("S.secReviewed === true && !syncPending()", timeout=15000)
        final_secs = sorted((round(m["time"], 4), m["type"]) for m in a.evaluate(secs))
        b.wait_for_function("(w) => S.secReviewed === true && S.sections.length === w.length"
                            " && w.every(([t, ty]) => S.sections.some(m => Math.abs(m.time - t) < 1e-3 && m.type === ty))",
                            arg=[list(x) for x in final_secs], timeout=15000)
        want = [(t_a, "intro"), (mf["time"], None), (t_a + 8 * b_len, "breakdown")]
        check(len(final_secs) == 3 and all(abs(x[0] - y[0]) < 1e-3 and x[1] == y[1] for x, y in zip(final_secs, want)),
              f"A and B agree on the markers: {final_secs}")
        a.keyboard.press("Escape")

        # The page against an API that doesn't send the suspect map yet.
        c = person("C (old API)", old_api=True)
        check(c.evaluate("susBars().length === 0 && expHits().length === 0 && gridOf() === null && breakHits().length === 0"),
              "old API: no suspect bars, no markers, no grid, no pattern breaks")
        c.click("#btn-suspect")
        check("no suspect map" in c.inner_text("#toast"), "old API: Next suspect says there's no suspect map")
        check(c.locator("#btn-section").is_disabled() and c.locator("#btn-sections-reviewed").is_disabled()
              and c.evaluate("S.sections.length === 0"), "old API: no section markers and the section buttons are off")
        check(c.evaluate("seedData() === null && seedsShown().length === 0") and c.locator("#btn-seeds").is_disabled(),
              "old API: no seed markers and Use seeds is off")
        c.focus("#overlay")
        c.keyboard.press("m")
        check(c.evaluate("S.sections.length === 0") and "updated reviewer server" in c.inner_text("#toast"), "old API: M says why it does nothing")
        # Old API (no notes): marking the track still works; the note box is off and says why.
        c.click("#btn-track-review")
        check(c.locator("#review-dlg").is_visible() and c.locator("#review-note").is_disabled()
              and "updated reviewer server" in c.inner_text("#review-dlg-msg"), "old API: the note box is off and says why")
        c.click("#review-dlg-skip")
        check(c.evaluate("isComplete()"), "old API: the whole track is marked reviewed")
        c.wait_for_function("!syncPending()", timeout=15000)
        a.wait_for_function("isComplete()", timeout=15000)
        check(True, "A sees C mark the whole track reviewed")
        c.click("#btn-track-review")  # unmark (the confirm is accepted)
        try:
            c.wait_for_function("!isComplete() && S.reviewed.length === 0", timeout=5000)
            unmarked = True
        except Exception:
            unmarked = False
        st = c.evaluate("({ complete: isComplete(), reviewed: S.reviewed, btn: document.getElementById('btn-track-review').textContent, toast: document.getElementById('toast').textContent, undo: S.undo.length })")
        check(unmarked, f"the same button takes the mark off the whole track: {st}")
        c.wait_for_function("!syncPending()", timeout=15000)
        a.wait_for_function("!isComplete() && S.reviewed.length === 0", timeout=15000)
        check(True, "A sees C take it off")
        c.wait_for_timeout(3500)  # C's own mark comes back in its next pull: its unmark must still win
        check(c.evaluate("S.reviewed.length") == 0 and a.evaluate("S.reviewed.length") == 0, "an unmark right after the mark sticks")
        check(c.evaluate("S.onsets.length") == n_final, "C sees the same labels")

        # --- reviewer notes
        check(a.locator("#btn-note-add").is_visible(), "there's a visible Add note button")
        a.evaluate("S.region = [10, 12]; drawAll()")
        a.click("#btn-note-add")
        a.fill("#note-text", "snares under the <b>sweep</b>  dropped")
        a.press("#note-text", "Enter")
        check(a.evaluate("S.notes.length === 1 && S.notes[0].range[0] === 10 && S.notes[0].range[1] === 12"),
              "A adds a note on the selected region")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function("S.notes.some(n => n.text === 'snares under the <b>sweep</b> dropped')", timeout=15000)
        check(True, "B sees A's note within seconds (cleaned: one space)")
        check(b.locator("#notes-list b").count() == 0 and "&lt;b&gt;" in b.inner_html("#notes-list"),
              "the note is shown as text, not HTML")
        b.locator("#notes-list li", has_text="sweep").get_by_role("button", name="Edit").click()
        b.fill("#note-text", "snares under the filter sweep all dropped")
        b.click("#note-save")
        b.wait_for_function("!syncPending()", timeout=15000)
        a.wait_for_function("S.notes.some(n => n.text === 'snares under the filter sweep all dropped')", timeout=15000)
        check(True, "A sees B's edit")
        a.evaluate("S.region = null; S.sel.clear()")
        a.click("#btn-note-add")
        a.fill("#note-text", "rim shots read as hats")
        a.click("#note-save")
        check(a.evaluate("S.notes.some(n => n.text === 'rim shots read as hats' && n.range === null)"), "a whole-track note")
        a.wait_for_function("!syncPending()", timeout=15000)
        a.evaluate("setView(60, 6)")
        a.locator("#notes-list .when:not(.whole)").click()
        check(a.evaluate("S.region[0] === 10 && S.region[1] === 12 && S.view.start <= 10 && S.view.start + S.view.dur >= 12"),
              "clicking a note jumps to its range")
        b.wait_for_function("S.notes.length === 2", timeout=15000)
        b.locator("#notes-list li", has_text="rim shots").get_by_role("button", name="Delete").click()
        b.wait_for_function("!syncPending()", timeout=15000)
        a.wait_for_function("S.notes.length === 1", timeout=15000)
        check(True, "A sees B delete a note")
        # Marking the track reviewed: all at once, then a box for a whole-track note.
        a.click("#btn-track-review")
        check(a.locator("#review-dlg").is_visible() and a.evaluate("isComplete()"), "Mark track reviewed marks the whole track and opens the note box")
        a.fill("#review-note", "kicks in the outro are\nall late")
        a.click("#review-dlg-save")
        check(not a.locator("#review-dlg").is_visible(), "saving closes the box")
        check(a.evaluate("S.notes.some(n => n.text === 'kicks in the outro are all late' && n.range === null)"), "the note is a whole-track note")
        check(a.inner_text("#btn-track-review") == "✓ Reviewed", "the button shows the track is reviewed")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function("isComplete() && S.notes.some(n => n.text === 'kicks in the outro are all late')", timeout=15000)
        check(b.inner_text("#btn-track-review") == "✓ Reviewed", "B sees the track reviewed, with the note")
        c.wait_for_timeout(4000)  # a few pulls of note operations
        check(c.locator("#btn-note-add").is_disabled() and "updated reviewer server" in c.inner_text("#notes-hint")
              and c.evaluate("S.notes.length") == 0, "old API: the notes panel is off and says why")
        check(c.evaluate("S.sections.length === 0 && S.secReviewed === false"), "old API: the page ignores the section operations it pulls")
        a.wait_for_function("!syncPending()", timeout=15000)
        minor_final = sorted((o["type"], round(o["time"], 4)) for o in a.evaluate("S.onsets.filter(o => o.minor)"))
        browser.close()

    deadline = time.monotonic() + 60
    exp = {}
    while time.monotonic() < deadline and not exp.get("ready"):
        with urllib.request.urlopen(args.api + "/api/export", timeout=10) as r:
            exp = json.loads(r.read())
        time.sleep(2)
    check(list(exp.get("tracks", {})) == [f"edm/drums_human/{stem}.drums.json"], "the export offers the edited track to the corpus")
    doc = json.loads(next(iter(exp["tracks"].values())))
    check(len(doc["onsets"]) == n_final and "suspect" not in doc and "expected" not in doc,
          f"the published file has the {n_final} labels and no markers or suspect data")
    notes = sorted(doc.get("notes") or [], key=lambda n: n["text"])
    check(notes == [{"text": "kicks in the outro are all late", "range": None},
                    {"text": "snares under the filter sweep all dropped", "range": [10.0, 12.0]}],
          "and the notes: the remaining ranged one and the whole-track one from Mark track reviewed")
    check(doc.get("complete") is True, "the published file is complete: the whole track is reviewed")
    got_minor = sorted((o["type"], o["time"]) for o in doc["onsets"] if o.get("minor") is True)
    check(len(minor_final) >= 2 and got_minor == minor_final and all(o.get("minor", True) is True for o in doc["onsets"]),
          f"and the minor hits, as \"minor\": true: {got_minor}")
    check(doc.get("sections_reviewed") is True and [(m["time"], m["type"]) for m in doc.get("sections") or []] == final_secs,
          f"and the section markers, reviewed: {doc.get('sections')}")
    check(not errors, "no page errors" + ("" if not errors else ": " + " | ".join(errors[:5])))
    print("browser: all checks passed")


if __name__ == "__main__":
    main()

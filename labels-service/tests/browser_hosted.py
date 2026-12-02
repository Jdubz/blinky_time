#!/usr/bin/env python3
"""Two browsers on one track, in the production shape: the page from one origin (the site), the API
on another (CORS). CI runs it with Playwright's Chromium:

    python tests/browser_hosted.py --page http://127.0.0.1:8000/ --api http://127.0.0.1:8767

Each person's edit shows up on the other's page within a few seconds, nothing has a Save button,
and the service's export offers the result to the corpus. The suspect strip, Next suspect, the beat
grid and the expected-hit markers work (a clicked marker becomes a label on both pages; markers are never saved),
reviewer notes sync between pages and are published with the labels, marking the track reviewed is
all or nothing and opens a box for a whole-track note, and the page still works against an API that
doesn't send the suspect map or notes yet.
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
                    body.pop("notes", None)
                    for t in body.get("tracks", []):
                        t.pop("suspect_s", None)
                        t.pop("suspect_left", None)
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
        check(grid and grid["beat_s"] > 0 and a.evaluate("gridOf() !== null && gridSlots(gridOf()).length > 0"),
              f"the track's beat grid is drawn ({grid and grid['bpm']} BPM)")
        pt = a.evaluate("(() => { const g = S.meta.suspect.grid, st = g.beat_s / 4, t = g.origin_s + 40.4 * st,"
                        " p = placeTime(t, 'snare'), k = Math.round((p.time - g.origin_s) / st);"
                        " return { k, off: Math.abs(p.time - (g.origin_s + k * st)), how: p.how }; })()")
        check(pt["k"] == 40 and pt["off"] <= 0.0151,
              f"a hit placed between grid lines lands on the nearest 16th (or the attack within 15 ms of it): {pt}")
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
        check(a.evaluate("Math.abs(S.region[0] - 10) < 1e-6 && Math.abs(S.region[1] - 20) < 0.02"),
              f"Shift+click extends a region whose start is off screen: {a.evaluate('S.region')}")
        # A stale anchor (a region set without one, e.g. by a note jump) never wins over the region's own start.
        a.evaluate("S.region = [50, 60]; S.regionAnchor = 10; S.sel.clear(); setView(66, 6)")
        a.keyboard.down("Shift")
        a.mouse.click(box["x"] + a.evaluate("t2x(70)"), box["y"] + a.evaluate("LANE.ruler.y + 9"))
        a.keyboard.up("Shift")
        check(a.evaluate("Math.abs(S.region[0] - 50) < 1e-6 && Math.abs(S.region[1] - 70) < 0.02"),
              f"Shift+click ignores a stale anchor: {a.evaluate('S.region')}")
        a.evaluate("S.region = null; S.regionAnchor = null; S.sel.clear(); drawAll()")
        st = a.evaluate("snapAllToGrid(true)")
        half_slot_ms = a.evaluate("1000 * S.meta.suspect.grid.beat_s / 8")
        check(st["hits"] == a.evaluate("S.onsets.length") and st["max_ms"] <= half_slot_ms + 15.1,
              f"snapping the track to the grid moves each hit at most half a 16th plus the attack window: {st}")

        # Copy a section's pattern and paste it over others: 4 bars copied, pasted over the next 8 (twice),
        # replacing every label there; each pasted hit sits at its copied place in the bar (or on the attack
        # within 15 ms of it). One undo takes the whole paste back, and the other page gets the result.
        a.evaluate("S.region = null; S.sel.clear(); drawAll()")
        cp = a.evaluate("""(() => {
            const g = S.meta.suspect.grid, bar = g.beat_s / 4 * g.slots_per_bar, half = g.beat_s / 8;
            const b0 = Math.max(1, Math.ceil((S.duration * 0.25 - g.origin_s) / bar)), a0 = g.origin_s + b0 * bar;
            const inSpan = (a, e) => S.onsets.filter(o => o.time >= a - half && o.time < e - half);
            const src = inSpan(a0, a0 + 4 * bar).map(o => ({ dt: o.time - a0, type: o.type }));
            S.region = [a0 + 0.3 * bar, a0 + 3.8 * bar];   // rough ends: copy snaps them to bars
            copyPattern();
            const n0 = S.onsets.length, t0 = a0 + 4 * bar, t1 = t0 + 8 * bar, before = inSpan(t0, t1).length;
            S.region = [t0 + 0.2 * bar, t1 - 0.2 * bar];
            pastePattern();
            const got = inSpan(t0, t1), off = [];
            for (const x of [...src.map(s => ({ ...s, t: t0 + s.dt })), ...src.map(s => ({ ...s, t: t0 + 4 * bar + s.dt }))]) {
                const m = got.filter(o => o.type === x.type).reduce((b, o) => Math.min(b, Math.abs(o.time - x.t)), Infinity);
                off.push(m);
            }
            return { bars: S.clip.bars, copied: src.length, before, after: got.length, maxOff: Math.max(0, ...off), n0, n1: S.onsets.length,
                     region: S.region, want: [t0, t1] };
        })()""")
        check(cp["bars"] == 4 and cp["copied"] > 0, f"Ctrl+C copies the region snapped to whole bars: {cp['bars']} bars, {cp['copied']} hits")
        check(cp["after"] == 2 * cp["copied"] and cp["maxOff"] <= 0.0151,
              f"Ctrl+V repeats it to fill 8 bars, replacing the {cp['before']} labels there with {cp['after']}, each in place "
              f"(worst {1000 * cp['maxOff']:.1f} ms)")
        check(abs(cp["region"][0] - cp["want"][0]) < 1e-6 and abs(cp["region"][1] - cp["want"][1]) < 1e-6,
              "the paste snaps the target region to bar lines")
        a.wait_for_function("!syncPending()", timeout=15000)
        n_paste = cp["n1"]
        b.wait_for_function(f"S.onsets.length === {n_paste}", timeout=15000)
        check(True, "B sees the paste within seconds")
        a.keyboard.press("Control+z")
        check(a.evaluate(f"S.onsets.length === {cp['n0']}"), "one Ctrl+Z takes the whole paste back")
        a.wait_for_function("!syncPending()", timeout=15000)
        b.wait_for_function(f"S.onsets.length === {cp['n0']}", timeout=15000)
        check(True, "and B sees the undo")
        a.evaluate("S.region = null; S.sel.clear(); drawAll()")

        # The page against an API that doesn't send the suspect map yet.
        c = person("C (old API)", old_api=True)
        check(c.evaluate("susBars().length === 0 && expHits().length === 0 && gridOf() === null && breakHits().length === 0"),
              "old API: no suspect bars, no markers, no grid, no pattern breaks")
        c.click("#btn-suspect")
        check("no suspect map" in c.inner_text("#toast"), "old API: Next suspect says there's no suspect map")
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
        check(not c.evaluate("isComplete()") and c.evaluate("S.reviewed.length") == 0, "the same button takes the mark off the whole track")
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
    check(not errors, "no page errors" + ("" if not errors else ": " + " | ".join(errors[:5])))
    print("browser: all checks passed")


if __name__ == "__main__":
    main()

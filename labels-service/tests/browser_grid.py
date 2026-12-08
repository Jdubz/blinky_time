#!/usr/bin/env python3
"""The drawn grid in a real browser, against the service on the real corpus (CI runs it after browser_hosted.py, on
the same server):

    python tests/browser_grid.py --page http://127.0.0.1:8000/ --api http://127.0.0.1:8767 --edm corpus/edm

On a track whose drums are reviewed (techno-minimal-emotion: its labels' 128 BPM, where the automatic grid is ADTOF's
192), the page draws the grid fitted to the labels (the one its section seed file records) and says so in the
toolbar; a kick double-clicked between lines lands on its 16th, the arrow key nudges it one 16th of it, and a
section marker double-clicked in the sections lane lands on its bar line, all with the real mouse and keyboard.
Opening the track sends nothing, and after the page's edits are saved every label the track had (its hits, a
marker placed off the bar lines before the page opened) is byte for byte what it was. An unreviewed track says
"grid: automatic". Each comparison is also run against a page drawing the wrong grid, and a copy of the labels
with one hit moved 0.1 ms, and must fail there. Fails on any page error.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

HELP_SEEN = "drumReviewer.helpSeen.v1"
STEM = "techno-minimal-emotion"
PRE_TAB = "tab-pregrid"


def check(cond: bool, what: str) -> None:
    print(("ok   " if cond else "FAIL ") + what, flush=True)
    if not cond:
        sys.exit(1)


def get(api: str, path: str):
    with urllib.request.urlopen(api + path, timeout=30) as r:
        return json.loads(r.read())


def post(api: str, path: str, body) -> dict:
    req = urllib.request.Request(api + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


def onset_rows(text: str) -> list[str]:
    """The file's onset lines, exactly as written (one per line: labelcheck.dumps_doc), without the commas."""
    body = text.split('"onsets": [', 1)[1]
    return [ln.strip().rstrip(",") for ln in body.splitlines() if ln.strip().startswith('{"time"')]


def unchanged(orig: list[str], now: list[str], added: list[str]) -> bool:
    """Every original row is still there, byte for byte, in order, and the only other rows are the added ones."""
    return [r for r in now if r not in added] == orig and all(r in now for r in added)


# Every bar and beat line of grid `gr` in view, against the vertical lines drawGrid strokes from the top of the
# waveform lane (its moveTo calls, recorded during one redraw): how many are missing.
LINES = """(gr) => {
  const xs = new Set(), proto = CanvasRenderingContext2D.prototype, mt = proto.moveTo, top = LANE.wave.y;
  proto.moveTo = function (x, y) { if (y === top) xs.add(x); return mt.call(this, x, y); };
  try { drawAll(); } finally { proto.moveTo = mt; }
  const v0 = S.view.start, v1 = v0 + S.view.dur, out = { bars: 0, beats: 0, missing: 0, drawn: xs.size };
  for (let k = Math.ceil((v0 - gr.origin_s) / gr.beat_s); gr.origin_s + k * gr.beat_s <= v1; k++) {
    const t = gr.origin_s + k * gr.beat_s; if (t < 0) continue;
    if (k % 4 === 0) out.bars++; else out.beats++;
    if (!xs.has(Math.round(t2x(t)) + 0.5)) out.missing++;
  }
  return out;
}"""


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--page", required=True)
    ap.add_argument("--api", required=True)
    ap.add_argument("--edm", required=True, type=Path, help="the corpus checkout the API serves (its edm/)")
    args = ap.parse_args()
    hp = args.edm / "drums_human" / f"{STEM}.drums.json"
    orig_text = hp.read_text()
    orig_rows = onset_rows(orig_text)
    seed_grid = json.loads((args.edm / "section_seeds" / f"{STEM}.json").read_text())["grid"]
    tracks = {t["stem"]: t for t in get(args.api, "/api/tracks")["tracks"]}
    check(tracks[STEM]["complete"] and not tracks[STEM].get("unpublished"), f"{STEM} is reviewed and untouched")
    unreviewed = next(s for s, t in tracks.items() if not t["complete"])

    # A section marker placed before the page opens, off the bar lines: the grid must never move it.
    t0 = get(args.api, f"/api/track?stem={STEM}")
    gr = t0["grid"]
    check(gr and gr["source"] == "labels" and abs(gr["bpm"] - 128.0) < 0.01,
          f"the API's grid for {STEM} is its labels' 128 BPM, not the automatic {t0['suspect']['grid']['bpm']:.0f}: {gr}")
    check((gr["beat_s"], gr["origin_s"]) == (seed_grid["beat_s"], seed_grid["origin_s"]),
          f"and it's the grid its section seeds record: {seed_grid}")
    bar = 4 * gr["beat_s"]
    pre_t = round(gr["origin_s"] + 20 * bar + 0.1234, 4)
    post(args.api, f"/api/ops?stem={STEM}", {"tab": PRE_TAB, "audio_sha256": t0["audio_sha256"],
                                             "duration": json.loads(orig_text)["duration"],
                                             "ops": [{"op": "section_add", "id": f"{PRE_TAB}-s1", "time": pre_t, "type": None}]})
    rev0 = get(args.api, f"/api/track?stem={STEM}")["rev"]

    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch()

        def person(name: str, stem: str):
            ctx = browser.new_context()
            ctx.add_init_script(f"localStorage.setItem({HELP_SEEN!r}, '1');")
            page = ctx.new_page()
            page.on("pageerror", lambda e: errors.append(f"{name}: {e}"))
            page.on("console", lambda m: m.type == "error" and not m.text.startswith(
                "Failed to load resource: the server responded with a status of 4") and errors.append(f"{name}: {m.text}"))
            page.goto(f"{args.page}#{stem}")
            page.wait_for_function("typeof S !== 'undefined' && S.meta !== null && S.duration > 0 && !!S.ana", timeout=120000)
            return page

        a = person("A", STEM)
        box = a.locator("#overlay").bounding_box()
        check(a.inner_text("#grid-src") == "grid: from your labels", f"the toolbar says which grid: {a.inner_text('#grid-src')!r}")
        check("128.0 BPM, from your labels" in a.inner_text("#info-track"), "and the track info its tempo")
        pg = a.evaluate("trackGrid()")
        check(pg["beat_s"] == gr["beat_s"] and pg["origin_s"] == gr["origin_s"]
              and a.evaluate("secGrid() === trackGrid() && snapGrid() === trackGrid() && gridOf() === trackGrid()"),
              "the page draws, snaps hits to and puts section markers on that one grid")

        # Loading changes nothing: the page shows the file's hits as they are, and sends nothing.
        a.wait_for_timeout(4000)
        # (JS numbers come back as ints when whole, and the page orders a kick and a snare at one time either way)
        shown = [json.dumps({"time": t, "type": ty})
                 for t, ty in sorted((float(t), ty) for t, ty in a.evaluate("S.onsets.map(o => [o.time, o.type])"))]
        check(shown == orig_rows, f"the page shows the file's {len(orig_rows)} hits, byte for byte")
        check(not a.evaluate("syncPending()") and get(args.api, f"/api/track?stem={STEM}")["rev"] == rev0,
              "and opening the track sent nothing")
        check(a.evaluate(f"S.sections.length === 1 && S.sections[0].time === {pre_t}"),
              f"the marker placed off the bar lines is where it was: {a.evaluate('S.sections')}")

        # The lines drawn are the labels' grid, bars and beats, and not the automatic one.
        a.evaluate(f"setView({gr['origin_s'] + 30 * bar}, 8)")
        lines = a.evaluate(f"({LINES})(trackGrid())")
        check(lines["bars"] >= 3 and lines["beats"] >= 9 and lines["missing"] == 0,
              f"every bar and beat line of the labels' grid in view is drawn: {lines}")
        auto = a.evaluate(f"({LINES})(S.meta.suspect.grid)")
        check(auto["missing"] >= (auto["bars"] + auto["beats"]) // 2, f"the automatic grid's lines are not: {auto}")
        # must fail: a page drawing the automatic grid
        a.evaluate("S._grid = S.meta.grid; S.meta.grid = S.meta.suspect.grid")
        wrong = a.evaluate(f"({LINES})(S._grid)")
        a.evaluate("S.meta.grid = S._grid; delete S._grid; drawAll(); updateInfo()")
        check(wrong["missing"] > 0, f"must fail: on a page drawing the automatic grid the check finds the labels' lines missing: {wrong}")

        # A kick double-clicked a third of a 16th past a line lands on that 16th (attack snap off, so exactly);
        # a 16th with no kick on it or the next one (where the nudge goes), and no automatic-grid line within 5 ms.
        a.evaluate("document.getElementById('snap-add').checked = false; document.getElementById('show-seeds').checked = false")
        st = gr["beat_s"] / 4
        spot = a.evaluate("""(() => { const g = trackGrid(), au = S.meta.suspect.grid, st = g.beat_s / 4, ast = au.beat_s / 4;
            for (let k = Math.ceil((S.duration * 0.3 - g.origin_s) / st); k * st < S.duration * 0.9; k++) {
              const t = g.origin_s + k * st, da = Math.abs(t - (au.origin_s + Math.round((t - au.origin_s) / ast) * ast));
              if (da > 0.005 && !S.onsets.some(o => o.type === 'kick' && (Math.abs(o.time - t) < 0.6 * st || Math.abs(o.time - t - st) < 0.6 * st)))
                return { t, k };
            } return null; })()""")
        check(spot is not None, f"an empty spot in the kick lane: {spot}")
        line_t = spot["t"]
        a.evaluate(f"setView({line_t} - 1, 2)")
        ky = box["y"] + a.evaluate("LANE.kick.y + LANE.kick.h / 2")
        n0 = a.evaluate("S.onsets.length")
        a.mouse.dblclick(box["x"] + a.evaluate(f"t2x({line_t + st / 3})"), ky)
        a.wait_for_function(f"S.onsets.length === {n0 + 1}")
        k1 = a.evaluate("S.onsets.find(o => S.sel.has(o.id))")
        check(k1["type"] == "kick" and abs(k1["time"] - line_t) < 1e-9,
              f"a double-clicked kick lands on the labels' 16th: {k1['time']} vs {line_t}")
        a.focus("#overlay")
        a.keyboard.press("ArrowRight")
        k2 = float(a.evaluate(f"S.onsets.find(o => o.id === {json.dumps(k1['id'])}).time"))
        check(abs(k2 - (line_t + st)) < 1e-9, f"→ nudges it one 16th of the labels' grid: {k2} vs {line_t + st}")

        # A section marker double-clicked 0.3 bar past a bar line lands on it.
        bl = a.evaluate("(() => { const g = trackGrid(), b = barLen(g); return g.origin_s + Math.round((S.duration * 0.6 - g.origin_s) / b) * b; })()")
        a.evaluate(f"setView({bl} - 2, 8)")
        sec_y = box["y"] + a.evaluate("LANE.sec.y + LANE.sec.h / 2")
        a.mouse.dblclick(box["x"] + a.evaluate(f"t2x({bl + 0.3 * bar})"), sec_y)
        a.wait_for_function("S.sections.length === 2")
        m = a.evaluate(f"S.sections.find(m => m.time !== {pre_t})")
        check(abs(m["time"] - round(bl, 4)) < 1e-9 and m["type"] is None, f"a double-clicked section marker lands on the labels' bar line: {m} vs {bl}")
        a.keyboard.press("Escape")
        a.wait_for_function("!syncPending()", timeout=15000)

        # An unreviewed track says it draws the automatic grid.
        b = person("B", unreviewed)
        check(b.inner_text("#grid-src") == "grid: automatic" and b.evaluate("trackGrid().source") == "automatic",
              f"an unreviewed track ({unreviewed}) says grid: automatic")
        browser.close()

    # After the save: every hit the file had is there byte for byte, plus the one kick; the old marker hasn't moved.
    deadline, exp = time.monotonic() + 90, {}
    path = f"edm/drums_human/{STEM}.drums.json"
    while time.monotonic() < deadline and not (exp.get("ready") and path in exp.get("tracks", {})):
        exp = get(args.api, "/api/export")
        time.sleep(2)
    check(path in exp.get("tracks", {}), "the export offers the edited track")
    text = exp["tracks"][path]
    doc = json.loads(text)
    new_row = json.dumps({"time": round(k2, 4), "type": "kick"})
    check(unchanged(orig_rows, onset_rows(text), [new_row]),
          f"the saved file keeps all {len(orig_rows)} hits byte for byte, plus the new kick {new_row}")
    check(sorted((s["time"], s["type"]) for s in doc["sections"]) == sorted([(pre_t, None), (round(bl, 4), None)]),
          f"and the marker placed before is where it was, beside the new one: {doc['sections']}")
    check(doc["complete"] is True and doc["reviewed_ranges"] == json.loads(orig_text)["reviewed_ranges"], "and it's still reviewed")
    # must fail: a save that moved one existing hit 0.1 ms, or dropped one
    moved = list(orig_rows)
    t_old = json.loads(moved[5])
    moved[5] = json.dumps({"time": round(t_old["time"] + 0.0001, 4), "type": t_old["type"]})
    check(not unchanged(orig_rows, sorted(moved + [new_row], key=lambda r: json.loads(r)["time"]), [new_row]),
          "must fail: the comparison catches a save that moved an existing hit 0.1 ms")
    check(not unchanged(orig_rows, orig_rows[:-1] + [new_row], [new_row]), "must fail: and one that dropped a hit")
    check(not errors, "no page errors" + ("" if not errors else ": " + " | ".join(errors[:5])))
    snapping(args)
    print("browser grid: all checks passed")



# ---------------------------------------------------------------------------------------------------------------
# Where a hit lands, the way a person places one (the owner, 2026-12-08: "when I try to create a kick anywhere
# besides the beginning of a bar it lands on the beginning of the bar"). Real double-clicks in the kick lane and
# K with the mouse over it, on a 16th mid-bar, on beats 2-4 and between 16ths, at three zooms, on a reviewed
# track ("grid: from your labels") and an automatic one, with no saved settings and with the settings older
# builds saved. Attack snap on, as the owner has it. A kick must land on the 16th nearest where it was pointed
# (on its line, or where pointed, each give or take the attack beside it): never on another line.
PREF_KEY = "drumReviewer.prefs.v1"
OLD_PREFS = {
    "no saved settings": None,
    "settings saved before the grid menu (#563)": {"rate": "1", "follow": True, "snap-grid": True, "snap-add": True,
                                                   "snap-ref": "attack", "show-grid": True},
    "settings saved with the grid menu at 1/4 (#563-#597)": {"rate": "1", "follow": True, "grid-div": "4", "snap-add": True,
                                                             "snap-ref": "attack", "show-grid": True},
}
ATTACK = 0.0151  # the attack snap's reach, at most (s)
# Every line drawn behind the lanes, during one redraw: its x and how bright (the grid's colour only).
DRAWN = """() => {
  const out = [], proto = CanvasRenderingContext2D.prototype, mt = proto.moveTo, top = LANE.wave.y;
  proto.moveTo = function (x, y) { if (y === top && String(this.strokeStyle).startsWith('rgba(200, 210, 255')) out.push(x); return mt.call(this, x, y); };
  try { drawMain(); } finally { proto.moveTo = mt; }
  return out;
}"""


def snapping(args) -> None:
    tracks = {t["stem"]: t for t in get(args.api, "/api/tracks")["tracks"]}
    reviewed = next(s for s in ("dnb-liquid-jungle", "trance-party", *tracks) if s in tracks and s != STEM and tracks[s]["complete"])
    auto = next(s for s in ("breakbeat-drive", *tracks) if s in tracks and not tracks[s]["complete"])
    fails: list[str] = []

    def soft(cond: bool, what: str) -> None:
        print(("ok   " if cond else "FAIL ") + what, flush=True)
        if not cond:
            fails.append(what)

    errors: list[str] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"])

        def person(stem: str, prefs):
            ctx = browser.new_context(viewport={"width": 1400, "height": 900})
            init = f"localStorage.setItem({HELP_SEEN!r}, '1');"
            if prefs is not None:
                init += f"localStorage.setItem({PREF_KEY!r}, {json.dumps(json.dumps(prefs))});"
            ctx.add_init_script(init)
            page = ctx.new_page()
            page.on("pageerror", lambda e: errors.append(f"{stem}: {e}"))
            page.goto(f"{args.page}#{stem}")
            page.wait_for_function("typeof S !== 'undefined' && S.meta !== null && S.duration > 0 && !!S.ana", timeout=120000)
            return page

        def place_kicks(pg, label: str, positions, bar_no: int, dur: float, key: bool) -> None:
            """Kicks at 16th positions of one bar (fractions: between 16ths), each by a real double-click or K."""
            g = pg.evaluate("trackGrid()")
            st, bar = g["beat_s"] / 4, g["beat_s"] * g["slots_per_bar"] / 4
            b0 = g["origin_s"] + bar_no * bar
            # the bar's own kicks off first, so every kick placed is a new one
            pg.evaluate(f"edit(() => {{ S.onsets = S.onsets.filter(o => o.type !== 'kick' || o.time < {b0 - st} || o.time > {b0 + bar + st}); S.sel.clear(); }})")
            box = pg.locator("#overlay").bounding_box()
            ky = round(box["y"] + pg.evaluate("LANE.kick.y + LANE.kick.h / 2"))
            for pos in positions:
                t = b0 + pos * st
                pg.evaluate(f"setView({t} - {dur} * 0.4, {dur})")
                cx = round(box["x"] + pg.evaluate(f"t2x({t})"))
                aim = pg.evaluate(f"x2t({cx} - {box['x']})")  # the time under the pixel actually clicked
                k = round((aim - g["origin_s"]) / st)
                line = g["origin_s"] + k * st
                n0 = pg.evaluate("S.onsets.length")
                if key:
                    pg.mouse.move(cx, ky)
                    pg.focus("#overlay")
                    pg.keyboard.press("k")
                else:
                    pg.mouse.dblclick(cx, ky)
                got = pg.evaluate("(() => { const o = S.onsets.find(o => S.sel.has(o.id)); return o ? { time: o.time, type: o.type } : null; })()")
                n1 = pg.evaluate("S.onsets.length")
                r = got["time"] if got else float("nan")
                kr = round((r - g["origin_s"]) / st) if got else None
                ok = (n1 == n0 + 1 and got["type"] == "kick" and kr == k
                      and (abs(r - line) <= ATTACK or abs(r - aim) <= ATTACK))
                how = "K" if key else "double-click"
                soft(ok, f"{label}, {dur:g} s view, {how} at 16th {pos:g} of bar {bar_no + 1}: {n1 - n0} kick(s) added, on 16th "
                         f"{kr - round((b0 - g['origin_s']) / st) if kr is not None else None} "
                         f"({r:.4f} s, aimed {aim:.4f} s, its 16th {line:.4f} s)")

        for prefs_name, prefs in OLD_PREFS.items():
            for stem in (reviewed, auto):
                pg = person(stem, prefs)
                src = pg.evaluate("trackGrid().source")
                label = f"{stem} (grid {src}, {prefs_name}, menu {pg.evaluate('document.getElementById(\"grid-div\").value')!r})"
                nbars = int(pg.evaluate("(() => { const g = trackGrid(); return Math.floor((S.duration - g.origin_s) / (g.beat_s * g.slots_per_bar / 4)); })()"))
                bar_no = nbars // 3
                for dur in (2.0, 6.0, 20.0):
                    for key in (False, True):
                        place_kicks(pg, label, (2, 4, 6, 8, 10, 12, 13), bar_no, dur, key)
                        place_kicks(pg, label, (2.3, 6.4, 9.7, 13.35), bar_no + 1, dur, key)
                        bar_no += 2
                # What's drawn is what's snapped to: every line drawn behind the lanes is a line of the grid the
                # menu picks (here, at a view where every line of it shows).
                g = pg.evaluate("trackGrid()")
                pg.evaluate(f"setView({g['origin_s'] + bar_no * g['beat_s'] * 4}, 2)")
                for div in pg.evaluate("[...document.getElementById('grid-div').options].map(o => o.value).filter(v => v !== 'off')"):
                    pg.select_option("#grid-div", div)
                    st = g["beat_s"] * 4 / int(div)
                    xs = pg.evaluate(f"({DRAWN})()")
                    stray = pg.evaluate(f"""((xs) => xs.filter(x => {{ const t = x2t(x), g = trackGrid();
                        const l = g.origin_s + Math.round((t - g.origin_s) / {st}) * {st}; return Math.abs(t2x(l) - x) > 1.001; }}))""", xs)
                    soft(len(xs) > 0 and not stray, f"{label}: on the 1/{div} grid every line drawn is a 1/{div} line a hit "
                                                    f"can land on ({len(xs)} drawn, {len(stray)} not)")
                pg.context.close()

        # Double-clicking while the track plays: the view follows the playhead, and the first click of the pair
        # moves the playhead (and so the view) before the second lands. The kick goes where the person pointed
        # when they pressed, not where the view has scrolled to since.
        pg = person(auto, None)
        g = pg.evaluate("trackGrid()")
        st = g["beat_s"] / 4
        box = pg.locator("#overlay").bounding_box()
        ky = round(box["y"] + pg.evaluate("LANE.kick.y + LANE.kick.h / 2"))
        pg.evaluate("""window._press = []; window.addEventListener('mousedown', (e) => {
            if (e.detail === 1) window._press.push(x2t(e.clientX - document.getElementById('overlay').getBoundingClientRect().left)); }, true)""")
        t0 = pg.evaluate("S.duration") * 0.55
        pg.evaluate(f"edit(() => {{ S.onsets = S.onsets.filter(o => o.type !== 'kick' || o.time < {t0 - 4} || o.time > {t0 + 8}); S.sel.clear(); }}); setView({t0}, 6); S.cursor = {t0}")
        pg.focus("#overlay")
        pg.keyboard.press("Space")
        pg.wait_for_timeout(400)
        soft(pg.evaluate("P.playing"), "the track plays")
        for frac in (0.7, 0.85):
            cx = round(box["x"] + frac * box["width"])
            n0 = pg.evaluate("S.onsets.length")
            pg.mouse.move(cx, ky)
            pg.mouse.down(click_count=1)
            pg.mouse.up(click_count=1)
            pg.wait_for_timeout(150)
            pg.mouse.down(click_count=2)
            pg.mouse.up(click_count=2)
            pg.wait_for_timeout(100)
            aim = pg.evaluate("window._press[window._press.length - 1]")
            got = pg.evaluate("(() => { const o = S.onsets.find(o => S.sel.has(o.id)); return o ? o.time : null; })()")
            k = round((aim - g["origin_s"]) / st)
            ok = got is not None and pg.evaluate("S.onsets.length") == n0 + 1 and round((got - g["origin_s"]) / st) == k
            soft(ok, f"{auto}, playing: a double-click at {frac:.0%} of the view lands on the 16th pointed at when pressed: "
                     f"{got} vs aimed {aim:.4f} (its 16th {g['origin_s'] + k * st:.4f})")
        pg.keyboard.press("Space")
        pg.context.close()
        browser.close()
    check(not errors, "no page errors while placing hits" + ("" if not errors else ": " + " | ".join(errors[:5])))
    check(not fails, f"every hit landed where it was pointed ({len(fails)} didn't)")


if __name__ == "__main__":
    main()

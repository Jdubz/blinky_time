#!/usr/bin/env python3
"""A training song in a real browser: it lists under its own heading, opens, and a selected section can be marked
reviewed by itself, while a test track stays all or nothing. Starts its own server on a copy of one edm/ track:

    python tests/browser_training.py --corpus path/to/blinky-corpus
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import shutil
import sys
import tempfile
import threading
from pathlib import Path

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import hosted
import server as srv

TRACK, SONG = "breakbeat-drive", "fma-1"


def check(cond: bool, what: str) -> None:
    print(("ok   " if cond else "FAIL ") + what, flush=True)
    if not cond:
        sys.exit(1)


def corpus(src: Path, root: Path) -> Path:
    """edm/ with one track, and the same track again as a training song whose audio is elsewhere."""
    for d in ("edm/drums_adtof", "edm/drums_suspect", "training/drums_adtof", "training/drums_suspect", "songs", "blinky_scoring"):
        (root / d).mkdir(parents=True)
    shutil.copy(src / "blinky_scoring" / "adtof_refine.py", root / "blinky_scoring")
    for d, suffix in (("drums_adtof", ".kick_weighted.json"), ("drums_suspect", ".json")):
        shutil.copy(src / "edm" / d / f"{TRACK}{suffix}", root / "edm" / d)
        shutil.copy(src / "edm" / d / f"{TRACK}{suffix}", root / "training" / d / f"{SONG}{suffix}")
    mp3 = src / "edm" / f"{TRACK}.mp3"
    shutil.copy(mp3, root / "edm")
    shutil.copy(mp3, root / "songs" / f"{SONG}.mp3")
    dur = json.loads((src / "edm" / "track_manifest.json").read_text())[TRACK]["duration"]
    (root / "edm" / "track_manifest.json").write_text(json.dumps({TRACK: {"duration": dur}}))
    (root / "training" / "track_manifest.json").write_text(json.dumps({SONG: {
        "audio_sha256": hashlib.sha256(mp3.read_bytes()).hexdigest(), "duration": dur, "title": "A <b>Title</b>",
        "artist": "Someone", "style": "breakbeat"}}))
    return root


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--corpus", type=Path, required=True)
    a = ap.parse_args()
    errors: list[str] = []
    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as p:
        root = corpus(a.corpus, Path(tmp) / "corpus")
        app = srv.App(srv.Corpus(root / "edm"), Path(tmp) / "state", hosted_mode=True, log=hosted.JsonLog(io.StringIO()),
                      training=srv.Corpus(root / "training", audio=root / "songs"))
        web = srv.make_server(app, "127.0.0.1", 0)
        threading.Thread(target=web.serve_forever, daemon=True).start()
        page = p.chromium.launch().new_page(bypass_csp=True)  # its waits are evaluated strings
        page.add_init_script("localStorage.setItem('drumReviewer.helpSeen.v1', '1');")
        page.on("pageerror", lambda e: errors.append(str(e)))
        page.goto(f"http://127.0.0.1:{web.server_address[1]}/")
        page.wait_for_function("S.tracks && S.tracks.length === 2")
        rows = page.locator("#tracks-body tr").all_inner_texts()
        check(len(rows) == 4 and rows[0].startswith("Test tracks") and TRACK in rows[1] and rows[2].startswith("Training songs"),
              "the two sets have their own headings")
        check("A <b>Title</b> – Someone (breakbeat)" in rows[3], "a training song shows its title and artist, as text")

        page.locator("#tracks-body tr").nth(3).click()
        page.wait_for_function("S.meta && S.duration > 0", timeout=60000)
        check(page.evaluate("S.stem") == SONG and page.evaluate("S.onsets.length") > 0, "it opens with its automatic labels")
        button = page.locator("#btn-track-review")
        page.evaluate("S.region = [10, 20]; S.regionAnchor = 10; updateInfo(); drawAll()")
        check(button.inner_text() == "Mark section reviewed", "with a section selected, the button marks that section")
        left = page.evaluate("susBars().reduce((s, b) => s + barLeft(b), 0)")
        page.focus("#overlay")
        page.keyboard.press("r")
        page.wait_for_function("!syncPending()", timeout=15000)
        check(page.evaluate("JSON.stringify(shownReviewed())") == "[[10,20]]", "R marks just the section")
        check(page.evaluate("susBars().reduce((s, b) => s + barLeft(b), 0)") <= left, "and its suspect bars count as checked")
        (text, _), = app._edited().values()
        doc = json.loads(text)
        check(doc["reviewed_ranges"] == [[10.0, 20.0]] and not doc["complete"], "the label file says which part was checked")
        check(button.inner_text() == "✓ Section reviewed", "the button says so")
        page.keyboard.press("Shift+R")
        check(page.evaluate("S.reviewed.length") == 0, "Shift+R takes that section's mark off")

        page.evaluate(f"openTrack({TRACK!r})")
        page.wait_for_function(f"S.stem === {TRACK!r} && S.duration > 0", timeout=60000)
        page.evaluate("S.region = [10, 20]; S.regionAnchor = 10; updateInfo(); drawAll()")
        check(button.inner_text() == "Mark track reviewed", "a test track is still all or nothing")
        web.shutdown()
    check(not errors, f"no page errors {errors}")


if __name__ == "__main__":
    main()

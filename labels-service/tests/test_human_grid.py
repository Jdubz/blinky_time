"""The drawn grid on the real corpus (the pinned `corpus/` submodule): every track whose drums are reviewed draws
blinky-corpus's own track_grid fitted to its human kicks and snares, the same grid its section seeds record, and
techno-minimal-emotion draws its labels' 128 BPM, not the suspect map's 192 (a 3/2 lock on ADTOF's hits). The
others draw the suspect map's grid. Loading a track never changes a byte of its labels.

Needs numpy and the corpus checkout (CI's labels-service job has both); without them it skips here and fails in CI.
Each must-fail check runs the same comparison against a broken fit and requires it to notice."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
from pathlib import Path

import pytest

import hosted
import server as srv

CORPUS = Path(__file__).resolve().parents[2] / "corpus"
EDM = CORPUS / "edm"

try:
    import numpy  # noqa: F401
    sys.path.insert(0, str(CORPUS))
    from blinky_scoring.adtof_refine import track_grid
    from blinky_scoring.section_seeds import grid_of
except ImportError as e:  # pragma: no cover - CI has both
    if os.environ.get("GITHUB_ACTIONS") == "true":
        raise
    pytest.skip(f"needs numpy and the corpus checkout ({e})", allow_module_level=True)


def human(stem: str) -> dict:
    return json.loads((EDM / "drums_human" / f"{stem}.drums.json").read_text())


def drums(doc: dict) -> tuple[list[float], list[float]]:
    return ([o["time"] for o in doc["onsets"] if o["type"] == "kick"],
            [o["time"] for o in doc["onsets"] if o["type"] == "snare"])


STEMS = sorted(p.stem for p in EDM.glob("*.mp3"))
COMPLETE = [s for s in STEMS if (EDM / "drums_human" / f"{s}.drums.json").is_file() and human(s).get("complete") is True]
IN_PROGRESS = [s for s in STEMS if s not in COMPLETE]


@pytest.fixture
def app(tmp_path):
    """The hosted service on the corpus checkout, its shared state in tmp (it writes nothing into the corpus)."""
    return srv.App(srv.Corpus(EDM), tmp_path / "state", hosted_mode=True, log=hosted.JsonLog(io.StringIO()))


def mismatches(app) -> list[str]:
    """Every way the drawn grids differ from the corpus: each reviewed track's must be track_grid on its human
    file, exactly (beat and origin as track_grid rounds them), and the grid its section seed file records; every
    other track's the suspect map's."""
    out = []
    for stem in COMPLETE:
        doc, g = human(stem), app.track(stem)["grid"]
        want = track_grid(*drums(doc), float(doc["duration"]))
        got = (g or {}).get("source"), (g or {}).get("beat_s"), (g or {}).get("origin_s")
        if got != ("labels", want["beat_s"], want["origin_s"]):
            out.append(f"{stem}: drawn {got}, track_grid {want['beat_s']} {want['origin_s']}")
        seeds = json.loads((EDM / "section_seeds" / f"{stem}.json").read_text())
        sg = seeds["grid"]
        if g and (sg["beat_s"], sg["origin_s"]) != (g["beat_s"], g["origin_s"]):
            out.append(f"{stem}: drawn {g['beat_s']} {g['origin_s']}, its section seeds' {sg['beat_s']} {sg['origin_s']}")
    for stem in IN_PROGRESS:
        g, auto = app.track(stem)["grid"], srv.Corpus(EDM).suspect(stem)["grid"]
        if g is None or g["source"] != "automatic" or (g["beat_s"], g["origin_s"]) != (auto["beat_s"], auto["origin_s"]):
            out.append(f"{stem} (in progress): drawn {g}, suspect map {auto}")
    return out


def test_the_corpus_has_reviewed_and_unreviewed_tracks():
    assert len(COMPLETE) >= 15 and IN_PROGRESS and "techno-minimal-emotion" in COMPLETE


def test_reviewed_tracks_draw_track_grid_on_their_labels_and_the_rest_the_suspect_maps(app):
    assert mismatches(app) == []


def test_the_seeds_were_fitted_to_these_labels():
    """The section seed files record their labels' fingerprint: the same files the grid is compared on."""
    for stem in COMPLETE:
        k, s = drums(human(stem))
        fp = hashlib.sha256(json.dumps({"kick": sorted(k), "snare": sorted(s)}, separators=(",", ":")).encode()).hexdigest()
        seeds = json.loads((EDM / "section_seeds" / f"{stem}.json").read_text())
        assert seeds["inputs"]["labels_fingerprint"] == fp, stem
        g, _ = grid_of(k, s, float(human(stem)["duration"]))
        assert (g.beat_s, g.origin_s) == (seeds["grid"]["beat_s"], seeds["grid"]["origin_s"]), stem


def test_techno_minimal_emotion_draws_128_not_192(app):
    t = app.track("techno-minimal-emotion")
    assert t["grid"]["source"] == "labels" and abs(t["grid"]["bpm"] - 128.0) < 0.01
    assert abs(t["suspect"]["grid"]["bpm"] - 192.0) < 0.1  # the automatic grid it replaces: ADTOF's 3/2 lock
    assert "reviewed kicks and snares" in t["grid"]["why"] and t["warning"] is None


def test_loading_changes_no_label(app):
    """Opening every track (and fitting its grid) leaves its shared labels byte for byte its human file, unedited,
    and the corpus files as they were."""
    files = {p: p.read_bytes() for p in (EDM / "drums_human").glob("*.drums.json")}
    for stem in STEMS:
        t = app.track(stem)
        assert t["rev"] == 0 and not t["edited"], stem
        assert app.store.text(stem) == app.c.human_path(stem).read_text(), stem
    assert {p: p.read_bytes() for p in files} == files


# --- must-fail: each broken fit is caught by the same comparison ------------------------------------------


@pytest.mark.parametrize("mutant", ["ignores the snares", "snares as kicks", "the automatic grid", "fits unreviewed tracks"])
def test_a_wrong_grid_is_caught(app, monkeypatch, mutant):
    real_fit, real_drawn = srv.Corpus.label_grid, srv.drawn_grid
    if mutant == "ignores the snares":
        monkeypatch.setattr(srv.Corpus, "label_grid", lambda self, k, s, d: real_fit(self, k, [], d))
    elif mutant == "snares as kicks":  # the hits without their roles: bar 1 can't find the backbeat
        monkeypatch.setattr(srv.Corpus, "label_grid", lambda self, k, s, d: real_fit(self, sorted(k + s), [], d))
    elif mutant == "the automatic grid":
        monkeypatch.setattr(srv, "drawn_grid", lambda c, doc, sus: real_drawn(c, None, sus))
    else:
        monkeypatch.setattr(srv, "drawn_grid", lambda c, doc, sus: real_drawn(c, doc and {**doc, "complete": True}, sus))
    assert mismatches(app), f"a grid that {mutant} went unnoticed"

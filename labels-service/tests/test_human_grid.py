"""The drawn grid on the real corpus (the pinned `corpus/` submodule): every track whose drums are reviewed draws
blinky-corpus's own track_grid fitted to its human kicks and snares, the same grid its section seeds record, and
techno-minimal-emotion draws its labels' 128 BPM, not the suspect map's 192 (a 3/2 lock on ADTOF's hits). The
others draw the suspect map's grid. Loading a track never changes a byte of its labels.

Once every track is reviewed (all 18 since blinky-corpus #61), the tests run on a view of the corpus (symlinks)
where one reviewed track's file is put back in progress (its reviewed range taken off), so the in-progress path
and its must-fail check still run.

Needs numpy and the corpus checkout (CI's labels-service job has both); without them it skips here and fails in CI.
Each must-fail check runs the same comparison against a broken fit and requires it to notice."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import hosted
import labelcheck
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


def human(stem: str, edm: Path = EDM) -> dict:
    return json.loads((edm / "drums_human" / f"{stem}.drums.json").read_text())


def drums(doc: dict) -> tuple[list[float], list[float]]:
    return ([o["time"] for o in doc["onsets"] if o["type"] == "kick"],
            [o["time"] for o in doc["onsets"] if o["type"] == "snare"])


STEMS = sorted(p.stem for p in EDM.glob("*.mp3"))
REAL_COMPLETE = [s for s in STEMS if (EDM / "drums_human" / f"{s}.drums.json").is_file() and human(s).get("complete") is True]


def _view(root: Path, unreview: str) -> Path:
    """The corpus as symlinks, with `unreview`'s human file a real copy that's in progress (no reviewed range)."""
    for p in CORPUS.iterdir():
        if p.name not in ("edm", ".git"):
            (root / p.name).symlink_to(p)
    edm = root / "edm"
    edm.mkdir()
    for p in EDM.iterdir():
        if p.name != "drums_human":
            (edm / p.name).symlink_to(p)
    (edm / "drums_human").mkdir()
    for p in (EDM / "drums_human").glob("*.drums.json"):
        if p.name != f"{unreview}.drums.json":
            (edm / "drums_human" / p.name).symlink_to(p)
    doc = {**human(unreview), "reviewed_ranges": [], "complete": False}
    (edm / "drums_human" / f"{unreview}.drums.json").write_text(labelcheck.dumps_doc(doc))
    return edm


@pytest.fixture(scope="module")
def corpus(tmp_path_factory):
    """The corpus the tests run on: the real one while it has a track in progress, else the view above with the
    first reviewed track (not techno-minimal-emotion) whose label grid differs from its suspect map's put back in
    progress."""
    if len(REAL_COMPLETE) < len(STEMS):
        edm = EDM
    else:
        c = srv.Corpus(EDM)

        def differs(s: str) -> bool:
            auto = (c.suspect(s) or {}).get("grid") if isinstance(c.suspect(s), dict) else None
            g = track_grid(*drums(human(s)), float(human(s)["duration"]))
            return auto is not None and (g["beat_s"], g["origin_s"]) != (auto["beat_s"], auto["origin_s"])

        pick = next(s for s in REAL_COMPLETE if s != "techno-minimal-emotion" and differs(s))
        edm = _view(tmp_path_factory.mktemp("corpus"), pick)
    complete = [s for s in STEMS if (edm / "drums_human" / f"{s}.drums.json").is_file() and human(s, edm).get("complete") is True]
    return SimpleNamespace(edm=edm, complete=complete, in_progress=[s for s in STEMS if s not in complete])


@pytest.fixture
def app(tmp_path, corpus):
    """The hosted service on the corpus checkout, its shared state in tmp (it writes nothing into the corpus)."""
    a = srv.App(srv.Corpus(corpus.edm), tmp_path / "state", hosted_mode=True, log=hosted.JsonLog(io.StringIO()))
    a.corpus = corpus
    return a


def mismatches(app) -> list[str]:
    """Every way the drawn grids differ from the corpus: each reviewed track's must be track_grid on its human
    file, exactly (beat and origin as track_grid rounds them), and the grid its section seed file records when that
    file was made from these labels (a stale one is the corpus's to regenerate); every other track's the suspect
    map's."""
    out, cp = [], app.corpus
    for stem in cp.complete:
        doc, g = human(stem, cp.edm), app.track(stem)["grid"]
        want = track_grid(*drums(doc), float(doc["duration"]))
        got = (g or {}).get("source"), (g or {}).get("beat_s"), (g or {}).get("origin_s")
        if got != ("labels", want["beat_s"], want["origin_s"]):
            out.append(f"{stem}: drawn {got}, track_grid {want['beat_s']} {want['origin_s']}")
        seeds = json.loads((cp.edm / "section_seeds" / f"{stem}.json").read_text())
        sg = seeds["grid"]
        if g and fitted(doc, seeds) and (sg["beat_s"], sg["origin_s"]) != (g["beat_s"], g["origin_s"]):
            out.append(f"{stem}: drawn {g['beat_s']} {g['origin_s']}, its section seeds' {sg['beat_s']} {sg['origin_s']}")
    for stem in cp.in_progress:
        g, auto = app.track(stem)["grid"], srv.Corpus(cp.edm).suspect(stem)["grid"]
        if g is None or g["source"] != "automatic" or (g["beat_s"], g["origin_s"]) != (auto["beat_s"], auto["origin_s"]):
            out.append(f"{stem} (in progress): drawn {g}, suspect map {auto}")
    return out


def test_the_corpus_has_reviewed_and_unreviewed_tracks(corpus):
    assert len(REAL_COMPLETE) >= 15 and "techno-minimal-emotion" in corpus.complete
    assert corpus.in_progress and len(corpus.complete) >= len(REAL_COMPLETE) - 1


def test_reviewed_tracks_draw_track_grid_on_their_labels_and_the_rest_the_suspect_maps(app):
    assert mismatches(app) == []


def fitted(doc: dict, seeds: dict) -> bool:
    """Whether a section seed file was made from these labels: its recorded fingerprint is theirs. The owner's
    edits make seed files stale between regenerations, and the corpus's own check skips those (not compared), so
    the grid is compared on the current ones only."""
    k, s = drums(doc)
    fp = hashlib.sha256(json.dumps({"kick": sorted(k), "snare": sorted(s)}, separators=(",", ":")).encode()).hexdigest()
    return seeds["inputs"]["labels_fingerprint"] == fp


def test_the_current_seeds_were_fitted_on_the_label_grid():
    """A seed file made from these labels records the grid track_grid fits to them. At least one is current."""
    current = 0
    for stem in REAL_COMPLETE:
        doc = human(stem)
        seeds = json.loads((EDM / "section_seeds" / f"{stem}.json").read_text())
        if not fitted(doc, seeds):
            continue
        current += 1
        g, _ = grid_of(*drums(doc), float(doc["duration"]))
        assert (g.beat_s, g.origin_s) == (seeds["grid"]["beat_s"], seeds["grid"]["origin_s"]), stem
    assert current, "no section seed file is current: regenerate them in the corpus"


def test_techno_minimal_emotion_draws_128_not_192(app):
    t = app.track("techno-minimal-emotion")
    assert t["grid"]["source"] == "labels" and abs(t["grid"]["bpm"] - 128.0) < 0.01
    assert abs(t["suspect"]["grid"]["bpm"] - 192.0) < 0.1  # the automatic grid it replaces: ADTOF's 3/2 lock
    assert "reviewed kicks and snares" in t["grid"]["why"] and t["warning"] is None


def test_loading_changes_no_label(app):
    """Opening every track (and fitting its grid) leaves its shared labels byte for byte its human file, unedited,
    and the corpus files as they were."""
    files = {p: p.read_bytes() for p in (app.corpus.edm / "drums_human").glob("*.drums.json")}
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

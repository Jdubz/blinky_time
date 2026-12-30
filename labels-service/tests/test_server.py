"""server.py over HTTP: the track list and seeding, shared edits from several pages, local mode's
file writes, and the refusals (traversal, size, cross-site, rate limits, other audio)."""

from __future__ import annotations

import http.client
import io
import json
import threading

import pytest
from conftest import DUR, KICKS, sha, write_json

import hosted
import labelcheck
import server as srv

SITE = "https://site.example.invalid"


class Web:
    def __init__(self, app, port):
        self.app, self.port = app, port

    def req(self, method, path, body=None, headers=None, raw=None):
        h = {"Host": "127.0.0.1"}
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        if data is not None:
            h["Content-Length"] = str(len(data))
        h.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request(method, path, body=data, headers=h)
        r = conn.getresponse()
        out = r.read()
        hd = dict(r.getheaders())
        conn.close()
        return r.status, hd, (json.loads(out) if hd.get("Content-Type", "").startswith("application/json") else out)

    def ops(self, stem, ops, tab="tab-aaaa", **kw):
        t = self.req("GET", f"/api/track?stem={stem}")[2]
        body = {"tab": tab, "audio_sha256": t["audio_sha256"], "duration": DUR, "ops": ops, **kw}
        return self.req("POST", f"/api/ops?stem={stem}", body)


def serve(app, **kw):
    s = srv.make_server(app, "127.0.0.1", 0, **kw)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    return s, Web(app, s.server_address[1])


@pytest.fixture
def web(edm):
    s, w = serve(srv.local_app(edm))
    yield w
    s.shutdown()
    s.server_close()


@pytest.fixture
def hosted_web(edm, tmp_path):
    log = io.StringIO()
    app = srv.App(srv.Corpus(edm), tmp_path / "state", hosted_mode=True, log=hosted.JsonLog(log),
                  limits={**srv.DEFAULT_LIMITS, "ops": (3, 3600.0)})
    s, w = serve(app, allow_hosts=("api.example.invalid",), cors_origins=(SITE,))
    w.log = log
    yield w
    s.shutdown()
    s.server_close()


def test_track_list_and_seeding(web, edm):
    write_json(edm / "drums_human" / "c.drums.json", {
        "schema": 1, "track": "c", "audio_sha256": sha(edm / "c.mp3"), "duration": DUR,
        "started_from": {"source": "drums_adtof"}, "reviewed_ranges": [[0.0, 5.0]], "complete": False,
        "onsets": [{"time": 4.0, "type": "kick"}], "updated": "2026-11-24T00:00:00+00:00"})
    st, _, b = web.req("GET", "/api/tracks")
    tracks = {t["stem"]: t for t in b["tracks"]}
    assert st == 200 and tracks["a"]["label_source"] == "drums_adtof" and tracks["c"]["label_source"] == "human"
    assert tracks["a"]["disagreement_between"] == ["drums_adtof", "kick_weighted"]
    a = web.req("GET", "/api/track?stem=a")[2]
    assert a["seed"] == "drums_adtof" and a["rev"] == 0 and len(a["onsets"]) == 19
    assert all(o["id"].startswith("h") for o in a["onsets"]) and a["references"]["drums_adtof"]["kick"] == KICKS
    c = web.req("GET", "/api/track?stem=c")[2]
    assert c["seed"] == "human" and [o["time"] for o in c["onsets"]] == [4.0] and c["reviewed_ranges"] == [[0.0, 5.0]]


def _suspect_map(schema=2):
    """A suspect map as blinky-corpus scripts/drum_suspect.py writes it: 5 bars of 2 s."""
    def bar(i, tier, **kw):
        row = {"bar": i, "start": 2.0 * i, "end": 2.0 * i + 2, "missing_kick": 0, "unexpected_kick": 0,
               "missing_snare": 0, "unexpected_snare": 0, "disagree": 0, "filter": False, "filter_z": 0.4,
               "score": 0.0, "rank": None, "tier": tier, **kw}
        if schema >= 2:
            row.setdefault("expected", [])
        return row
    bars = [bar(0, None), bar(1, "high", missing_snare=2, disagree=3, filter=True, score=4.5, rank=1,
                                 expected=[{"time": 2.5012, "type": "snare", "p": 1.0, "attack": 1.4, "at": "attack"},
                                           {"time": 3.5, "type": "snare", "p": 0.75, "attack": 1.3, "at": "grid"}]),
            bar(2, "medium", disagree=1, score=1.0, rank=2), bar(3, "low", missing_kick=1, score=0.6, rank=3,
                                                               expected=[{"time": 6.0, "type": "kick", "p": 0.5, "attack": 2.0, "at": "attack"}]),
            bar(4, None)]
    if schema < 2:
        for b in bars:
            b.pop("expected", None)
    return {"schema": schema, "track": "a", "duration": DUR, "grid": {"bpm": 120.0}, "ranges": [], "bars": bars}


def test_the_suspect_map_passes_its_pattern_breaks(web, edm):
    """Schema 3: each bar's `unexpected` hits. The pattern-break snares of a track whose gate passed go to
    the page as `breaks` (it rings those labels); a failed gate, or kicks, stay bar-level evidence."""
    m = _suspect_map(schema=3)
    m["bars"][1]["unexpected"] = [{"time": 2.37501, "type": "snare", "share": 0.094},
                                  {"time": 2.9, "type": "kick", "share": 0.05}]
    m["grid"] = {"bpm": 120.0, "beat_s": 0.5, "origin_s": 0.0, "slots_per_bar": 16,
                 "pattern": {"snare_slot_share": [0.0] * 16, "off_pattern_share": 0.35, "gate": "passed"}}
    write_json(edm / "drums_suspect" / "a.json", m)
    assert web.req("GET", "/api/track?stem=a")[2]["suspect"]["breaks"] == [
        {"time": 2.375, "type": "snare", "share": 0.09}]
    m["grid"]["pattern"]["gate"] = "failed: the top snare slot is in 0.20 of the bars (< 0.6)"
    write_json(edm / "drums_suspect" / "a.json", m)
    assert web.req("GET", "/api/track?stem=a")[2]["suspect"]["breaks"] == []
    with pytest.raises(ValueError):
        srv.suspect_public({**m, "bars": [{**m["bars"][1], "unexpected": [{"time": 1, "type": "snare", "share": 3}]}]})


def test_the_suspect_map_passes_its_beat_grid(web, edm):
    """The page draws the map's fitted grid behind the lanes. An older map without beat and origin
    has none; a grid with them out of range is a malformed map."""
    m = _suspect_map()
    write_json(edm / "drums_suspect" / "a.json", m)
    assert web.req("GET", "/api/track?stem=a")[2]["suspect"]["grid"] is None  # bpm only: no grid
    m["grid"] = {"bpm": 139.0007, "beat_s": 0.431652, "origin_s": 0.4797, "slots_per_bar": 16, "fit_within_12ms": 1.0,
                 "fit_residual_ms_median": 2.73, "bars": 68}
    write_json(edm / "drums_suspect" / "a.json", m)
    assert web.req("GET", "/api/track?stem=a")[2]["suspect"]["grid"] == {
        "beat_s": 0.431652, "origin_s": 0.4797, "slots_per_bar": 16, "bpm": 139.001, "fit": 1.0}
    for bad in ({"beat_s": 0.0, "origin_s": 0.0}, {"beat_s": 0.5, "origin_s": 0.0, "slots_per_bar": 7},
                {"beat_s": "x", "origin_s": 0.0}):
        with pytest.raises(ValueError):
            srv.suspect_public({**m, "grid": bad})


# --- the drawn grid: the reviewed labels' fit, else the suspect map's (drawn_grid) ----------------------

# A stand-in for blinky-corpus blinky_scoring/adtof_refine.py (the real one needs numpy: test_human_grid.py runs
# it on the real corpus): 120 BPM from the first kick, and the corpus's ValueError on too few labels.
STUB_GRID_CODE = """
SLOTS = 16
def track_grid(kicks, snares, duration, tempo_hint=None):
    if len(kicks) + len(snares) < 16:
        raise ValueError(f"only {len(kicks) + len(snares)} kick/snare labels: too few to fit a grid")
    return {"bpm": 120.0, "beat_s": 0.5, "origin_s": round(min(kicks), 4), "fit_within_12ms": 1.0,
            "fit_residual_ms_median": 0.5, "bars": int(duration // 2)}
"""
AUTO = {"bpm": 119.0, "beat_s": 0.504202, "origin_s": 0.25, "slots_per_bar": 16, "fit_within_12ms": 0.9}


def _with_auto_grid(edm):
    write_json(edm / "drums_suspect" / "a.json", {**_suspect_map(), "grid": AUTO})


def test_an_unreviewed_track_draws_the_automatic_grid(web, edm):
    (edm.parent / "blinky_scoring").mkdir()
    (edm.parent / "blinky_scoring" / "adtof_refine.py").write_text(STUB_GRID_CODE)
    _with_auto_grid(edm)
    g = web.req("GET", "/api/track?stem=a")[2]["grid"]
    assert g == {"beat_s": 0.504202, "origin_s": 0.25, "slots_per_bar": 16, "bpm": 119.0, "fit": 0.9,
                 "source": "automatic", "why": f"{srv.GRID_WHY_AUTO}: the drums aren't marked reviewed yet"}
    web.ops("a", [{"op": "review", "a": 0, "b": 5, "on": True}])  # half reviewed is not reviewed
    assert web.req("GET", "/api/track?stem=a")[2]["grid"]["source"] == "automatic"
    assert web.req("GET", "/api/track?stem=b")[2]["grid"] is None  # no suspect map, not reviewed: no grid


def test_a_reviewed_track_draws_its_labels_grid_refitted_on_load(web, edm):
    """Complete: the corpus's track_grid on the shared labels. Refitted on each load (the page's open or
    reload), never live; loading changes nothing in the state or the file; the suspect map's grid stays as is."""
    (edm.parent / "blinky_scoring").mkdir()
    (edm.parent / "blinky_scoring" / "adtof_refine.py").write_text(STUB_GRID_CODE)
    _with_auto_grid(edm)
    web.ops("a", [{"op": "review", "a": 0, "b": DUR, "on": True}])
    hp = edm / "drums_human" / "a.drums.json"
    before = hp.read_bytes()
    t = web.req("GET", "/api/track?stem=a")[2]
    assert t["grid"] == {"beat_s": 0.5, "origin_s": 0.5, "slots_per_bar": 16, "bpm": 120.0, "fit": 1.0,
                         "source": "labels", "why": srv.GRID_WHY_LABELS}
    assert t["suspect"]["grid"]["origin_s"] == 0.25  # the hint is untouched
    rev = t["rev"]
    t2 = web.req("GET", "/api/track?stem=a")[2]
    assert t2["rev"] == rev and t2["onsets"] == t["onsets"] and hp.read_bytes() == before  # loading writes nothing
    kick0 = next(o for o in t["onsets"] if o["time"] == 0.5)
    web.ops("a", [{"op": "move", "id": kick0["id"], "time": 0.3}])
    assert web.req("GET", "/api/track?stem=a")[2]["grid"]["origin_s"] == 0.3  # the next load refits


def test_a_reviewed_track_that_doesnt_fit_draws_the_automatic_grid(web, edm):
    (edm.parent / "blinky_scoring").mkdir()
    (edm.parent / "blinky_scoring" / "adtof_refine.py").write_text(STUB_GRID_CODE)
    _with_auto_grid(edm)
    t = web.req("GET", "/api/track?stem=a")[2]
    web.ops("a", [{"op": "review", "a": 0, "b": DUR, "on": True}]
            + [{"op": "del", "id": o["id"]} for o in t["onsets"][:10]])
    g = web.req("GET", "/api/track?stem=a")[2]["grid"]
    assert g["source"] == "automatic" and g["origin_s"] == 0.25
    assert "didn't fit a grid: only 9 kick/snare labels" in g["why"]


def test_without_the_grid_code_a_reviewed_track_says_why(web, edm):
    """An older corpus (no blinky_scoring/adtof_refine.py) or no numpy: the automatic grid, and the reason."""
    _with_auto_grid(edm)
    web.ops("a", [{"op": "review", "a": 0, "b": DUR, "on": True}])
    g = web.req("GET", "/api/track?stem=a")[2]["grid"]
    assert g["source"] == "automatic" and "the grid code didn't load" in g["why"]
    assert "The beat grid isn't fitted to your labels" in web.req("GET", "/api/track?stem=a")[2]["warning"]  # said loudly


def test_track_without_a_suspect_map(web):
    assert web.req("GET", "/api/track?stem=a")[2]["suspect"] is None
    a = {t["stem"]: t for t in web.req("GET", "/api/tracks")[2]["tracks"]}["a"]
    assert a["suspect_s"] is None and a["suspect_left"] is None


def test_track_with_a_suspect_map(web, edm):
    write_json(edm / "drums_suspect" / "a.json", _suspect_map())
    sus = web.req("GET", "/api/track?stem=a")[2]["suspect"]
    # the lane: high and medium bars only, with their evidence
    assert [(b["start"], b["tier"]) for b in sus["bars"]] == [(2.0, "high"), (4.0, "medium")]
    assert sus["bars"][0] == {"start": 2.0, "end": 4.0, "tier": "high", "rank": 1, "filter": True, "missing_kick": 0,
                              "missing_snare": 2, "disagree": 3, "unexpected_kick": 0, "unexpected_snare": 0}
    # the markers: every bar's expected hits, low tier included
    assert sus["expected"] == [{"time": 2.5012, "type": "snare", "p": 1.0, "at": "attack"},
                               {"time": 3.5, "type": "snare", "p": 0.75, "at": "grid"},
                               {"time": 6.0, "type": "kick", "p": 0.5, "at": "attack"}]
    a = {t["stem"]: t for t in web.req("GET", "/api/tracks")[2]["tracks"]}["a"]
    assert a["suspect_s"] == 4.0 and a["suspect_left"] == 1.0
    web.ops("a", [{"op": "review", "a": 0, "b": 3, "on": True}])  # half the high bar
    a = {t["stem"]: t for t in web.req("GET", "/api/tracks")[2]["tracks"]}["a"]
    assert a["suspect_left"] == 0.75
    # hints only: nothing of the map reaches the labels
    doc = json.loads((edm / "drums_human" / "a.drums.json").read_text())
    assert len(doc["onsets"]) == 19 and 2.5012 not in [o["time"] for o in doc["onsets"]] and "suspect" not in doc


def test_schema_1_suspect_map_has_bars_but_no_expected_hits(web, edm):
    write_json(edm / "drums_suspect" / "a.json", _suspect_map(schema=1))
    sus = web.req("GET", "/api/track?stem=a")[2]["suspect"]
    assert len(sus["bars"]) == 2 and sus["expected"] == [] and sus["schema"] == 1


def test_unreadable_suspect_map_is_said_not_fatal(web, edm):
    (edm / "drums_suspect").mkdir()
    (edm / "drums_suspect" / "a.json").write_text('{"schema": 2, "bars": [{"start": "x", "tier": "high"}]}')
    st, _, t = web.req("GET", "/api/track?stem=a")
    assert st == 200 and t["suspect"] is None and "suspect map is unreadable" in t["warning"]
    assert len(t["onsets"]) == 19


def _section_seeds():
    """Seed section markers as blinky-corpus scripts/section_seeds.py writes them: 120 BPM, a 2 s bar."""
    return {"schema": 1, "track": "a", "purpose": "suggestions, never truth", "generator": "scripts/section_seeds.py",
            "inputs": {"labels": "edm/drums_human/a.drums.json", "labels_fingerprint": "0" * 64,
                       "labels_complete": True, "audio_sha256": "0" * 64},
            "params": {}, "grid": {"bpm": 120.0, "beat_s": 0.5, "origin_s": 0.0, "slots_per_bar": 16,
                                   "fit_within_12ms": 1.0, "fit_residual_ms_median": 0.0},
            "bars": 5, "seeds": [{"time": 6.0, "bar": 4, "type": "drop", "why": ["pattern", "kicks"]},
                                 {"time": 2.0, "bar": 2, "type": None, "why": ["harmony"]}]}


def test_track_with_section_seeds(web, edm):
    """The page gets the seeds (sorted) and the human labels' bar grid; the track list counts them. They're
    hints: nothing of them reaches the shared state or the label file until someone adds a marker."""
    write_json(edm / "section_seeds" / "a.json", _section_seeds())
    t = web.req("GET", "/api/track?stem=a")[2]
    assert t["section_seeds"] == {
        "schema": 1, "labels_complete": True,
        "seeds": [{"time": 2.0, "type": None, "bar": 2, "why": ["harmony"]},
                  {"time": 6.0, "type": "drop", "bar": 4, "why": ["pattern", "kicks"]}],
        "grid": {"beat_s": 0.5, "origin_s": 0.0, "slots_per_bar": 16, "bpm": 120.0, "fit": 1.0}}
    assert t["sections"] == [] and t["sections_reviewed"] is False
    tracks = {x["stem"]: x for x in web.req("GET", "/api/tracks")[2]["tracks"]}
    assert tracks["a"]["section_seeds"] == 2 and tracks["b"]["section_seeds"] is None
    web.ops("a", [{"op": "review", "a": 0, "b": 1, "on": True}])  # any edit writes the file
    doc = json.loads((edm / "drums_human" / "a.drums.json").read_text())
    assert "sections" not in doc and "sections_reviewed" not in doc and "section_seeds" not in doc
    # Accepting one is an ordinary marker: the owner's, with whatever type it was given.
    web.ops("a", [{"op": "section_add", "id": "tab-aaaa-s1", "time": 6.0, "type": "drop"}])
    doc = json.loads((edm / "drums_human" / "a.drums.json").read_text())
    assert doc["sections"] == [{"time": 6.0, "type": "drop"}] and doc["sections_reviewed"] is False


def test_track_without_section_seeds(web):
    assert web.req("GET", "/api/track?stem=a")[2]["section_seeds"] is None


@pytest.mark.parametrize("bad", [
    {"seeds": "x"},
    {"seeds": [{"time": 1.0, "type": "chorus", "why": ["pattern"]}]},
    {"seeds": [{"time": 1.0, "type": None, "why": []}]},
    {"seeds": [{"time": 1.0, "type": None, "why": ["vibes"]}]},
    {"seeds": [{"time": "x", "type": None, "why": ["pattern"]}]},
    {"schema": 0},
    {"grid": {"beat_s": 0.0, "origin_s": 0.0}},
])
def test_malformed_section_seeds_raise(bad):
    with pytest.raises(ValueError):
        srv.section_seeds_public({**_section_seeds(), **bad})


def test_unreadable_section_seeds_are_said_not_fatal(web, edm):
    write_json(edm / "section_seeds" / "a.json", {**_section_seeds(), "seeds": [{"time": 1.0, "type": "chorus", "why": ["pattern"]}]})
    st, _, t = web.req("GET", "/api/track?stem=a")
    assert st == 200 and t["section_seeds"] is None and "seed section markers are unreadable" in t["warning"]
    assert len(t["onsets"]) == 19


def test_notes_two_pages_and_the_file(web, edm):
    t = web.req("GET", "/api/track?stem=a")[2]
    assert t["notes"] == []
    st, _, b = web.ops("a", [{"op": "note_add", "id": "tab-aaaa-n1", "text": "rim shots\tread as <i>hats</i>", "range": [1, 2.5]}])
    assert st == 200
    web.ops("a", [{"op": "note_edit", "id": "tab-aaaa-n1", "range": None}], tab="tab-bbbb")
    pulled = web.req("GET", f"/api/ops?stem=a&since={t['rev']}")[2]
    assert [(by, op["op"]) for _, by, op in pulled["ops"]] == [("tab-aaaa", "note_add"), ("tab-bbbb", "note_edit")]
    assert pulled["ops"][0][2]["text"] == "rim shots read as <i>hats</i>"  # cleaned on the server
    assert web.req("GET", "/api/track?stem=a")[2]["notes"] == [
        {"id": "tab-aaaa-n1", "text": "rim shots read as <i>hats</i>", "range": None}]
    doc = json.loads((edm / "drums_human" / "a.drums.json").read_text())
    assert doc["notes"] == [{"text": "rim shots read as <i>hats</i>", "range": None}]
    assert labelcheck.check_schema(doc, "a", sha(edm / "a.mp3"), DUR) == []


@pytest.mark.parametrize("op", [
    {"op": "note_add", "id": "n1x", "text": "\u200b", "range": None},
    {"op": "note_add", "id": "n1x", "text": "x" * 1001, "range": None},
    {"op": "note_add", "id": "n1x", "text": "x", "range": [5, 99]},
    {"op": "note_add", "id": "n1x", "text": ["x"], "range": None},
])
def test_bad_notes_are_refused(web, op):
    assert web.ops("a", [op])[0] == 400
    assert web.req("GET", "/api/track?stem=a")[2]["notes"] == []


def test_sections_two_pages_and_the_file(web, edm):
    t = web.req("GET", "/api/track?stem=a")[2]
    assert t["sections"] == [] and t["sections_reviewed"] is False
    st, _, b = web.ops("a", [{"op": "section_add", "id": "tab-aaaa-s1", "time": 2.00004, "type": None},
                             {"op": "section_add", "id": "tab-aaaa-s2", "time": 6.0, "type": "drop"}])
    assert st == 200
    assert web.ops("a", [{"op": "section_type", "id": "tab-aaaa-s1", "type": "build"},
                         {"op": "sections_reviewed", "on": True}], tab="tab-bbbb")[0] == 200
    pulled = web.req("GET", f"/api/ops?stem=a&since={t['rev']}")[2]
    assert [(by, op["op"]) for _, by, op in pulled["ops"]] == [
        ("tab-aaaa", "section_add"), ("tab-aaaa", "section_add"), ("tab-bbbb", "section_type"), ("tab-bbbb", "sections_reviewed")]
    assert pulled["ops"][0][2]["time"] == 2.0  # rounded to 4 decimals on the server
    t2 = web.req("GET", "/api/track?stem=a")[2]
    assert t2["sections"] == [{"id": "tab-aaaa-s1", "time": 2.0, "type": "build"}, {"id": "tab-aaaa-s2", "time": 6.0, "type": "drop"}]
    assert t2["sections_reviewed"] is True and len(t2["onsets"]) == len(t["onsets"])
    doc = json.loads((edm / "drums_human" / "a.drums.json").read_text())  # local mode: written at once
    assert doc["sections"] == [{"time": 2.0, "type": "build"}, {"time": 6.0, "type": "drop"}] and doc["sections_reviewed"] is True
    assert labelcheck.check_schema(doc, "a", sha(edm / "a.mp3"), DUR) == []
    tracks = {x["stem"]: x for x in web.req("GET", "/api/tracks")[2]["tracks"]}
    assert tracks["a"]["sections"] == 2 and tracks["a"]["sections_reviewed"] is True
    assert tracks["b"]["sections"] == 0 and tracks["b"]["sections_reviewed"] is False


def test_sections_start_from_the_human_file(web, edm):
    write_json(edm / "drums_human" / "c.drums.json", {
        "schema": 1, "track": "c", "audio_sha256": sha(edm / "c.mp3"), "duration": DUR,
        "started_from": {"source": "drums_adtof"}, "reviewed_ranges": [], "complete": False,
        "onsets": [{"time": 4.0, "type": "kick"}], "updated": "2026-12-04T00:00:00+00:00",
        "sections_reviewed": True, "sections": [{"time": 0.0, "type": "intro"}, {"time": 5.0, "type": None}]})
    t = web.req("GET", "/api/track?stem=c")[2]
    assert [(m["time"], m["type"]) for m in t["sections"]] == [(0.0, "intro"), (5.0, None)] and t["sections_reviewed"] is True
    assert {x["stem"]: x for x in web.req("GET", "/api/tracks")[2]["tracks"]}["c"]["sections"] == 2
    assert not t["edited"]  # opening it changes nothing


@pytest.mark.parametrize("op", [
    {"op": "section_add", "id": "s1x", "time": 1.0, "type": "chorus"},
    {"op": "section_add", "id": "s1x", "time": 99.0, "type": None},
    {"op": "section_add", "id": "s1x", "time": 1.0},
    {"op": "sections_reviewed", "on": "true"},
])
def test_bad_sections_are_refused(web, op):
    assert web.ops("a", [op])[0] == 400
    t = web.req("GET", "/api/track?stem=a")[2]
    assert t["sections"] == [] and t["sections_reviewed"] is False


def test_opening_a_track_doesnt_make_it_human(web):
    web.req("GET", "/api/track?stem=a")
    a = {t["stem"]: t for t in web.req("GET", "/api/tracks")[2]["tracks"]}["a"]
    assert a["label_source"] == "drums_adtof" and not a["has_human"] and a["updated"] is None
    web.ops("a", [{"op": "del", "id": "h1"}])
    a = {t["stem"]: t for t in web.req("GET", "/api/tracks")[2]["tracks"]}["a"]
    assert a["label_source"] == "human" and a["counts"]["kick"] == 9


def test_local_mode_writes_each_change(web, edm):
    hp = edm / "drums_human" / "a.drums.json"
    web.req("GET", "/api/track?stem=a")
    assert not hp.exists()  # opening a track writes nothing
    st, _, b = web.ops("a", [{"op": "del", "id": "h1"}, {"op": "review", "a": 0, "b": 2, "on": True}])
    assert st == 200 and b["rev"] == 2 and b["unpublished"] is False and b["published"]
    doc = json.loads(hp.read_text())
    assert len(doc["onsets"]) == 18 and doc["reviewed_ranges"] == [[0.0, 2.0]] and doc["complete"] is False
    assert labelcheck.check_schema(doc, "a", sha(edm / "a.mp3"), DUR) == []


def test_two_pages_see_each_others_edits(web):
    t = web.req("GET", "/api/track?stem=a")[2]
    rev0 = t["rev"]
    web.ops("a", [{"op": "move", "id": "h1", "time": 0.51}], tab="tab-aaaa")
    web.ops("a", [{"op": "add", "id": "tab-bbbb-1", "time": 9.9, "type": "snare"}], tab="tab-bbbb")
    pulled = web.req("GET", f"/api/ops?stem=a&since={rev0}")[2]
    assert [(by, op["op"]) for _, by, op in pulled["ops"]] == [("tab-aaaa", "move"), ("tab-bbbb", "add")]
    v = web.req("GET", "/api/track?stem=a")[2]
    times = {o["id"]: o["time"] for o in v["onsets"]}
    assert times["h1"] == 0.51 and times["tab-bbbb-1"] == 9.9


@pytest.mark.parametrize("ops,status", [
    ([{"op": "add", "id": "x", "time": 99.0, "type": "kick"}], 400),
    ([{"op": "add", "id": "x", "time": 1.0, "type": "hihat"}], 400),
    ("nope", 400),
])
def test_bad_ops_are_refused(web, ops, status):
    assert web.ops("a", ops)[0] == status
    assert web.req("GET", "/api/track?stem=a")[2]["rev"] == 0


def test_other_audio_is_refused(web):
    st, _, b = web.ops("a", [{"op": "del", "id": "h1"}], audio_sha256="0" * 64)
    assert st == 409 and "audio" in b["error"]


@pytest.mark.parametrize("path", ["/api/track?stem=../a", "/api/track?stem=..%2Fedm%2Fa", "/api/track?stem=/etc/passwd",
                                  "/api/track?stem=a%00", "/audio/..%2Ftrack_manifest.mp3", "/api/track?stem=nope",
                                  "/api/track", "/api/ops?stem=a&since=x"])
def test_bad_paths(web, path):
    assert web.req("GET", path)[0] in (400, 404)


def test_post_refusals(web):
    data = json.dumps({"ops": []}).encode()
    assert web.req("POST", "/api/ops?stem=a", raw=data, headers={"Content-Type": "text/plain"})[0] == 415
    assert web.req("POST", "/api/ops?stem=a", raw=b"x", headers={"Content-Type": "application/json",
                                                                 "Content-Length": str(srv.MAX_POST_BYTES + 1)})[0] == 413
    assert web.req("POST", "/api/ops?stem=a", {"ops": []}, headers={"Origin": "https://evil.example"})[0] == 403
    assert web.req("GET", "/api/tracks", headers={"Host": "evil.example"})[0] == 403  # DNS rebinding
    assert web.req("POST", "/api/save?stem=a", {"x": 1})[0] == 404  # no saves any more


def test_audio_range(web, edm):
    raw = (edm / "a.mp3").read_bytes()
    st, h, b = web.req("GET", "/audio/a.mp3", headers={"Range": "bytes=10-19"})
    assert st == 206 and b == raw[10:20] and h["Content-Range"] == f"bytes 10-19/{len(raw)}"


def test_page_and_version(web):
    st, h, b = web.req("GET", "/")
    assert st == 200 and b"<title>Drum Reviewer</title>" in b and b'name="drum-reviewer-version"' in b
    assert web.req("GET", "/api/config")[2]["version"] == srv.VERSION


# --- hosted ---------------------------------------------------------------------------------


def test_hosted_cors_headers_logs(hosted_web):
    w = hosted_web
    pre = {"Origin": SITE, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}
    st, h, _ = w.req("OPTIONS", "/api/ops?stem=a", headers=pre)
    assert st == 204 and h["Access-Control-Allow-Origin"] == SITE
    assert w.req("OPTIONS", "/api/ops?stem=a", headers={**pre, "Origin": "https://evil.example"})[0] == 403
    st, h, _ = w.req("GET", "/api/tracks", headers={"Origin": SITE})
    assert h["Access-Control-Allow-Origin"] == SITE and "frame-ancestors 'none'" in h["Content-Security-Policy"]
    assert w.ops("a", [{"op": "del", "id": "h1"}])[0] == 200
    evs = [json.loads(line) for line in w.log.getvalue().splitlines()]
    assert any(e["event"] == "edit" and e["ops"] == 1 for e in evs)
    assert all(len(e["ip"]) == 16 for e in evs if e["event"] == "http") and "127.0.0.1" not in w.log.getvalue()
    assert w.req("GET", "/api/config")[2]["publishing"] == "off"  # no clone to follow main in this test


def test_hosted_writes_nothing_into_the_clone(hosted_web, edm):
    hosted_web.ops("a", [{"op": "del", "id": "h1"}])
    assert not (edm / "drums_human").exists()
    assert hosted_web.req("GET", "/api/track?stem=a")[2]["unpublished"] is True


def test_note_edits_share_the_edit_rate_limit(hosted_web):
    codes = [hosted_web.ops("a", [{"op": "note_add", "id": f"n-{i}", "text": f"note {i}", "range": None}])[0] for i in range(4)]
    assert codes == [200, 200, 200, 429]


def test_section_edits_share_the_edit_rate_limit(hosted_web):
    ops = [[{"op": "section_add", "id": "s-1", "time": 1.0, "type": None}], [{"op": "section_type", "id": "s-1", "type": "drop"}],
           [{"op": "sections_reviewed", "on": True}], [{"op": "section_del", "id": "s-1"}]]
    assert [hosted_web.ops("a", o)[0] for o in ops] == [200, 200, 200, 429]


def test_edit_rate_limit(hosted_web):
    codes = [hosted_web.ops("a", [{"op": "move", "id": "h1", "time": 0.5 + i / 100}])[0] for i in range(5)]
    assert codes[:3] == [200, 200, 200] and codes[3] == 429


def test_migrating_the_old_drafts(edm, tmp_path):
    """The first hosted version kept a draft per person; the newest becomes the track's shared state."""
    st = tmp_path / "state"
    doc = {"schema": 1, "track": "a", "audio_sha256": sha(edm / "a.mp3"), "duration": DUR,
           "started_from": {"source": "drums_adtof"}, "reviewed_ranges": [], "complete": False,
           "onsets": [{"time": t, "type": "kick"} for t in KICKS[:5]], "updated": "2026-11-26T02:11:18+00:00",
           "draft": True, "contributor": "Owner"}
    write_json(st / "drafts" / "a" / "n-0123456789abcdef0123.json", doc)
    write_json(st / "drafts" / "a" / "c-older-client-id.json", {**doc, "onsets": [], "updated": "2026-01-01T00:00:00+00:00"})
    write_json(st / "locks.json", {"locks": []})
    write_json(st / "pending.json", {"pending": {}})
    app = srv.App(srv.Corpus(edm), st, hosted_mode=True, log=hosted.JsonLog(io.StringIO()))
    app.migrate_old_state()
    v = app.store.view("a")
    assert [o["time"] for o in v["onsets"]] == KICKS[:5] and v["edited"]
    assert not (st / "drafts").exists() and not (st / "locks.json").exists() and not (st / "pending.json").exists()
    app.migrate_old_state()  # idempotent
    assert app.store.view("a")["rev"] == 1


def test_import_doc_refuses_other_audio(edm, tmp_path):
    app = srv.local_app(edm)
    with pytest.raises(srv.ApiError):
        app.import_doc("a", {"audio_sha256": "0" * 64, "onsets": []})
    app.import_doc("b", {"audio_sha256": sha(edm / "b.mp3"), "onsets": [{"time": 2.0, "type": "snare"}],
                         "duration": DUR})
    # local mode: an import is written like any edit
    assert json.loads((edm / "drums_human" / "b.drums.json").read_text())["onsets"] == [
        {"time": 2.0, "type": "snare"}]


# --- minor hits and their candidates ---------------------------------------------------------------------


def test_minor_hits_start_from_the_human_file_and_round_trip(web, edm):
    """A human file's "minor": true hits come back minor (the page draws them so), the track list counts them,
    a minor op writes the flag, and the file is byte for byte what it was after flagging and unflagging."""
    hp = write_json(edm / "drums_human" / "c.drums.json", {
        "schema": 1, "track": "c", "audio_sha256": sha(edm / "c.mp3"), "duration": DUR,
        "started_from": {"source": "drums_adtof"}, "reviewed_ranges": [], "complete": False,
        "onsets": [{"time": 3.875, "type": "snare", "minor": True}, {"time": 4.0, "type": "kick"}],
        "updated": "2026-12-08T00:00:00+00:00"})
    t = web.req("GET", "/api/track?stem=c")[2]
    assert [(o["time"], o.get("minor")) for o in t["onsets"]] == [(3.875, True), (4.0, None)] and not t["edited"]
    assert {x["stem"]: x for x in web.req("GET", "/api/tracks")[2]["tracks"]}["c"]["minor"] == 1
    kick = t["onsets"][1]["id"]
    web.ops("c", [{"op": "minor", "id": kick, "on": True}])
    doc = json.loads(hp.read_text())
    assert doc["onsets"] == [{"time": 3.875, "type": "snare", "minor": True}, {"time": 4.0, "type": "kick", "minor": True}]
    pulled = web.req("GET", f"/api/ops?stem=c&since={t['rev']}")[2]
    assert [op for _, _, op in pulled["ops"]] == [{"op": "minor", "id": kick, "on": True}]
    st, _, b = web.ops("c", [{"op": "minor", "id": kick, "on": "yes"}])
    assert st == 400


def _minor_seeds():
    """Minor-hit candidates as blinky-corpus scripts/minor_seeds.py writes them."""
    return {"schema": 1, "track": "a", "purpose": "suggestions, never truth", "generator": "scripts/minor_seeds.py",
            "inputs": {"labels": "edm/drums_human/a.drums.json", "labels_fingerprint": "0" * 64,
                       "labels_complete": True, "audio_sha256": "0" * 64},
            "params": {}, "beat_s": 0.5, "levels": {},
            "candidates": [{"time": 5.0, "type": "snare", "db": -7.04, "why": ["quiet"]},
                           {"time": 2.5, "type": "kick", "db": -9.2, "why": ["quiet", "before_louder"]}]}


def test_track_with_minor_seeds(web, edm):
    """The page gets the candidates (sorted); they're hints: nothing of them reaches the state or the file."""
    write_json(edm / "minor_seeds" / "a.json", _minor_seeds())
    t = web.req("GET", "/api/track?stem=a")[2]
    assert t["minor_seeds"] == {"schema": 1, "labels_complete": True, "candidates": [
        {"time": 2.5, "type": "kick", "db": -9.2, "why": ["quiet", "before_louder"]},
        {"time": 5.0, "type": "snare", "db": -7.0, "why": ["quiet"]}]}
    assert all("minor" not in o for o in t["onsets"])
    web.ops("a", [{"op": "review", "a": 0, "b": 1, "on": True}])  # any edit writes the file
    assert "minor" not in (edm / "drums_human" / "a.drums.json").read_text()
    assert web.req("GET", "/api/track?stem=b")[2]["minor_seeds"] is None


@pytest.mark.parametrize("bad", [
    {"candidates": "x"},
    {"candidates": [{"time": 1.0, "type": "hihat", "db": -7.0, "why": ["quiet"]}]},
    {"candidates": [{"time": 1.0, "type": "kick", "db": -7.0, "why": []}]},
    {"candidates": [{"time": 1.0, "type": "kick", "db": -7.0, "why": ["vibes"]}]},
    {"candidates": [{"time": 1.0, "type": "kick", "db": "x", "why": ["quiet"]}]},
    {"schema": 0},
])
def test_malformed_minor_seeds_raise(bad):
    with pytest.raises(ValueError):
        srv.minor_seeds_public({**_minor_seeds(), **bad})


def test_unreadable_minor_seeds_are_said_not_fatal(web, edm):
    write_json(edm / "minor_seeds" / "a.json", {**_minor_seeds(), "candidates": "x"})
    st, _, t = web.req("GET", "/api/track?stem=a")
    assert st == 200 and t["minor_seeds"] is None and "minor-hit candidates are unreadable" in t["warning"]


# --- the training songs: a second set, whose audio isn't in the corpus --------------------------


@pytest.fixture
def training_web(edm, tmp_path):
    songs = tmp_path / "songs"
    songs.mkdir()
    for s in ("fma-1", "fma-2"):
        (songs / f"{s}.mp3").write_bytes(s.encode() * 50)
        write_json(edm.parent / "training" / "drums_adtof" / f"{s}.kick_weighted.json", {"onsets": [{"time": 1.0, "type": "kick"}]})
    write_json(edm.parent / "training" / "track_manifest.json", {
        "_comment": "c",
        "fma-1": {"audio_sha256": sha(songs / "fma-1.mp3"), "duration": DUR, "title": "T", "artist": "A", "style": "dnb"},
        "fma-2": {"audio_sha256": "0" * 64, "duration": DUR, "style": "house"},   # another recording's
        "fma-3": {"audio_sha256": "1" * 64, "duration": DUR, "style": "house"}})  # audio not on this server
    app = srv.App(srv.Corpus(edm), tmp_path / "state", hosted_mode=True, log=hosted.JsonLog(io.StringIO()),
                  training=srv.Corpus(edm.parent / "training", audio=songs))
    s, w = serve(app)
    w.songs = songs
    yield w
    s.shutdown()
    s.server_close()


def test_a_training_song_lists_opens_plays_and_keeps_a_partial_review(training_web):
    w = training_web
    tracks = {t["stem"]: t for t in w.req("GET", "/api/tracks")[2]["tracks"]}
    assert tracks["a"]["set"] == "edm" and tracks["fma-1"]["set"] == "training" and tracks["fma-1"]["title"] == "T"
    t = w.req("GET", "/api/track?stem=fma-1")[2]
    assert t["set"] == "training" and t["seed"] == "drums_adtof" and [o["time"] for o in t["onsets"]] == [1.0]
    assert w.req("GET", "/audio/fma-1.mp3")[2] == (w.songs / "fma-1.mp3").read_bytes()
    assert w.ops("fma-1", [{"op": "review", "a": 0.5, "b": 3.0, "on": True}])[0] == 200
    edited = w.app._edited()
    ((path, (text, _)),) = edited.items()
    doc = json.loads(text)
    assert path == "training/drums_human/fma-1.drums.json"
    assert doc["reviewed_ranges"] == [[0.5, 3.0]] and doc["complete"] is False
    assert w.app._check(path, text, None) == []
    listed = {t["stem"]: t for t in w.req("GET", "/api/tracks")[2]["tracks"]}["fma-1"]
    assert listed["reviewed_s"] == 2.5 and not listed["complete"]


def test_the_wrong_or_missing_recording_is_refused(training_web):
    st, _, b = training_web.req("GET", "/api/track?stem=fma-2")
    assert st == 409 and "isn't the recording" in b["error"]
    st, _, b = training_web.req("GET", "/api/track?stem=fma-3")
    assert st == 404 and "isn't on this server" in b["error"]
    assert training_web.req("GET", "/api/tracks")[0] == 200  # one bad song never hides the others


def test_without_their_audio_folder_there_are_no_training_songs(edm, web):
    write_json(edm.parent / "training" / "track_manifest.json", {"fma-1": {"audio_sha256": "0" * 64, "duration": DUR}})
    assert {t["set"] for t in web.req("GET", "/api/tracks")[2]["tracks"]} == {"edm"}
    assert web.req("GET", "/api/track?stem=fma-1")[0] == 404

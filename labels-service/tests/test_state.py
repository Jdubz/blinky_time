"""state.py: one shared set of labels per track, edited by operations."""

from __future__ import annotations

import json

import pytest
from conftest import DUR

import labelcheck
import state

SHA = "a" * 64


def init(onsets=((1.0, "kick"), (1.5, "snare"), (2.0, "kick")), **kw):
    return {"onsets": [{"time": t, "type": ty} for t, ty in onsets], "reviewed_ranges": [],
            "started_from": {"source": "drums_adtof"}, "seed": "drums_adtof", "audio_sha256": SHA,
            "duration": DUR, "updated": None, **kw}


@pytest.fixture
def store(tmp_path):
    changed = []
    s = state.TrackStore(tmp_path / "tracks", lambda stem: init(), on_change=changed.append)
    s.changed = changed
    return s


def apply(store, *ops, tab="tab-aaaa"):
    return store.apply("a", list(ops), tab, SHA, DUR, DUR)


def test_starts_from_the_initial_labels(store):
    v = store.view("a")
    assert v["rev"] == 0 and not v["edited"]
    assert [(o["id"], o["time"], o["type"]) for o in v["onsets"]] == [
        ("h1", 1.0, "kick"), ("h2", 1.5, "snare"), ("h3", 2.0, "kick")]
    assert not store.edited_since_base("a")


def test_operations(store):
    rev = apply(store, {"op": "add", "id": "tab-aaaa-1", "time": 3.00004, "type": "snare"},
                {"op": "move", "id": "h1", "time": 1.0123}, {"op": "type", "id": "h3", "type": "snare"},
                {"op": "del", "id": "h2"}, {"op": "review", "a": 0, "b": 4, "on": True},
                {"op": "review", "a": 1, "b": 2, "on": False})
    assert rev == 6 and store.changed == ["a"]
    v = store.view("a")
    assert [(o["id"], o["time"], o["type"]) for o in v["onsets"]] == [
        ("h1", 1.0123, "kick"), ("h3", 2.0, "snare"), ("tab-aaaa-1", 3.0, "snare")]
    assert v["reviewed_ranges"] == [[0.0, 1.0], [2.0, 4.0]] and v["edited"]


def test_edits_from_two_pages_both_land(store):
    """Two people on one track: different hits, no overwrite; the same hit, the later edit wins."""
    apply(store, {"op": "move", "id": "h1", "time": 1.01}, tab="tab-aaaa")
    apply(store, {"op": "del", "id": "h3"}, {"op": "move", "id": "h1", "time": 1.02}, tab="tab-bbbb")
    v = store.view("a")
    assert {o["id"]: o["time"] for o in v["onsets"]} == {"h1": 1.02, "h2": 1.5}


def test_stale_operations_change_nothing(store):
    apply(store, {"op": "del", "id": "h1"})
    rev = apply(store, {"op": "move", "id": "h1", "time": 1.2}, {"op": "type", "id": "h1", "type": "snare"},
                {"op": "move", "id": "h2", "time": 1.5})  # gone, gone, no-op
    assert rev == 1 and len(store.view("a")["onsets"]) == 2


def test_a_batch_that_changes_nothing_touches_nothing(store):
    apply(store, {"op": "del", "id": "h1"})
    before = (store.text("a"), store.edited_at("a"), list(store.changed))
    rev = apply(store, {"op": "del", "id": "h1"}, {"op": "move", "id": "h2", "time": 1.5})  # both no-ops
    assert rev == 1 and (store.text("a"), store.edited_at("a"), store.changed) == before


def test_pull(store):
    apply(store, {"op": "move", "id": "h1", "time": 1.1}, tab="tab-aaaa")
    apply(store, {"op": "del", "id": "h2"}, tab="tab-bbbb")
    assert store.since("a", 2) == {"rev": 2, "ops": []}
    got = store.since("a", 0)
    assert got["rev"] == 2 and [(r, by, op["op"]) for r, by, op in got["ops"]] == [
        (1, "tab-aaaa", "move"), (2, "tab-bbbb", "del")]
    assert store.since("a", 1)["ops"][0][0] == 2
    assert store.since("a", 5)["reset"]  # from the future: reload


def test_pull_too_far_behind_reloads(store, monkeypatch):
    monkeypatch.setattr(state, "KEEP_OPS", 3)
    for i in range(6):
        apply(store, {"op": "move", "id": "h1", "time": 1 + i / 100})
    assert store.since("a", 0)["reset"] and not store.since("a", 4).get("reset")


@pytest.mark.parametrize("op,msg", [
    ({"op": "add", "id": "x1", "time": 1.0, "type": "hihat"}, "kick or snare"),
    ({"op": "add", "id": "x1", "time": DUR + 1, "type": "kick"}, "out of range"),
    ({"op": "add", "id": "x1", "time": float("nan"), "type": "kick"}, "out of range"),
    ({"op": "move", "id": "../x", "time": 1.0}, "hit id"),
    ({"op": "review", "a": 3, "b": 2, "on": True}, "review range"),
    ({"op": "review", "a": 1, "b": 2, "on": "yes"}, "review range"),
    ({"op": "drop_table"}, "bad operation"),
])
def test_bad_operations_are_refused_whole(store, op, msg):
    with pytest.raises(state.OpError, match=msg):
        apply(store, {"op": "move", "id": "h1", "time": 1.2}, op)
    assert store.view("a")["rev"] == 0  # all or nothing


def test_audio_and_tab_checks(store):
    with pytest.raises(state.OpError, match="audio changed"):
        store.apply("a", [{"op": "del", "id": "h1"}], "tab-aaaa", "b" * 64, DUR, DUR)
    with pytest.raises(state.OpError, match="tab"):
        store.apply("a", [{"op": "del", "id": "h1"}], "x", SHA, DUR, DUR)
    with pytest.raises(state.OpError):
        store.apply("a", [], "tab-aaaa", SHA, DUR, DUR)


def test_state_survives_a_restart(store, tmp_path):
    apply(store, {"op": "del", "id": "h1"}, {"op": "review", "a": 0, "b": DUR, "on": True})
    again = state.TrackStore(tmp_path / "tracks", lambda stem: pytest.fail("not re-seeded"))
    v = again.view("a")
    assert v["rev"] == 2 and len(v["onsets"]) == 2 and v["reviewed_ranges"] == [[0.0, DUR]]


def test_the_label_file(store, edm):
    apply(store, {"op": "add", "id": "n1", "time": 1.0, "type": "kick"},  # an exact duplicate of h1
          {"op": "review", "a": 0.0004, "b": 5.00049, "on": True},
          {"op": "review", "a": 5.0104, "b": DUR, "on": True})  # rounding closes the gap
    doc = json.loads(store.text("a"))
    assert doc["onsets"] == [{"time": 1.0, "type": "kick"}, {"time": 1.5, "type": "snare"},
                             {"time": 2.0, "type": "kick"}]
    assert doc["complete"] is True and doc["reviewed_ranges"] == [[0.0, DUR]]
    sha_a = labelcheck.file_sha256(edm / "a.mp3")
    assert labelcheck.check_schema({**doc, "audio_sha256": sha_a}, "a", sha_a, DUR) == []


def test_reset_and_import(store):
    apply(store, {"op": "del", "id": "h1"})
    rev = store.reset("a", init(onsets=((4.0, "kick"),), base_blob="abc"))
    assert rev == 2 and store.since("a", 1)["reset"] and store.base_blob("a") == "abc"
    v = store.view("a")
    assert [o["time"] for o in v["onsets"]] == [4.0] and not v["edited"]  # main's version: nothing to publish
    # a page still on the old generation: its operations find no hit and change nothing
    assert apply(store, {"op": "del", "id": "h1"}, {"op": "move", "id": "h2", "time": 1.6}) == rev
    assert [o["time"] for o in store.view("a")["onsets"]] == [4.0] and v["onsets"][0]["id"] == "r2h1"
    store.import_doc("b", init(onsets=((5.0, "snare"),)))
    assert store.edited_since_base("b") and store.view("b")["rev"] == 1  # an import is an edit: it gets published


# --- reviewer notes ----------------------------------------------------------------------------


def test_note_operations(store):
    rev = apply(store, {"op": "note_add", "id": "tab-aaaa-n1", "text": "snares under the sweep all dropped", "range": [1.0, 4.5]},
                {"op": "note_add", "id": "tab-aaaa-n2", "text": "rim shots read as hats", "range": None})
    assert rev == 2 and store.edited_since_base("a")
    apply(store, {"op": "note_edit", "id": "tab-aaaa-n1", "text": "snares under the sweep dropped"},
          {"op": "note_edit", "id": "tab-aaaa-n2", "range": [0.5, 1.0]})
    assert store.view("a")["notes"] == [
        {"id": "tab-aaaa-n1", "text": "snares under the sweep dropped", "range": [1.0, 4.5]},
        {"id": "tab-aaaa-n2", "text": "rim shots read as hats", "range": [0.5, 1.0]}]
    apply(store, {"op": "note_edit", "id": "tab-aaaa-n2", "range": None}, {"op": "note_del", "id": "tab-aaaa-n1"})
    assert store.view("a")["notes"] == [{"id": "tab-aaaa-n2", "text": "rim shots read as hats", "range": None}]
    rev = store.view("a")["rev"]
    assert apply(store, {"op": "note_del", "id": "tab-aaaa-n1"}) == rev  # gone already: nothing changes
    doc = store.doc("a")
    assert doc["notes"] == [{"text": "rim shots read as hats", "range": None}]
    assert labelcheck.check_notes(doc["notes"], DUR) == []
    assert '"notes": [\n    {"text": "rim shots read as hats", "range": null}\n  ],' in store.text("a")


def test_note_text_is_cleaned(store):
    apply(store, {"op": "note_add", "id": "n-x", "text": "  two\nlines‮ and\x00 a <b>tag</b>  ", "range": None})
    assert store.view("a")["notes"][0]["text"] == "two lines and a <b>tag</b>"  # plain text, kept as text


@pytest.mark.parametrize("op", [
    {"op": "note_add", "id": "n-x", "text": "", "range": None},
    {"op": "note_add", "id": "n-x", "text": " ​\x07 ", "range": None},  # nothing left after cleaning
    {"op": "note_add", "id": "n-x", "text": "x" * (labelcheck.MAX_NOTE_CHARS + 1), "range": None},
    {"op": "note_add", "id": "n-x", "text": 5, "range": None},
    {"op": "note_add", "id": "n-x", "text": "x"},  # no range key
    {"op": "note_add", "id": "n-x", "text": "x", "range": [2.0, 1.0]},
    {"op": "note_add", "id": "n-x", "text": "x", "range": [0.0, DUR + 5]},
    {"op": "note_add", "id": "n-x", "text": "x", "range": "0-1"},
    {"op": "note_add", "id": "n x", "text": "x", "range": None},
    {"op": "note_edit", "id": "n-x"},
])
def test_bad_note_operations_are_refused(store, op):
    with pytest.raises(state.OpError):
        apply(store, op)
    assert store.view("a")["rev"] == 0


def test_note_cap(store):
    apply(store, *[{"op": "note_add", "id": f"n-{i}", "text": f"note {i}", "range": None} for i in range(labelcheck.MAX_NOTES)])
    with pytest.raises(state.OpError, match="at most"):
        apply(store, {"op": "note_add", "id": "n-extra", "text": "one too many", "range": None})
    apply(store, {"op": "note_add", "id": "n-0", "text": "re-adding an existing id edits it", "range": None})
    assert len(store.view("a")["notes"]) == labelcheck.MAX_NOTES


def test_notes_from_the_human_file_and_a_reset(tmp_path):
    notes = [{"text": "from main", "range": [1.0, 2.0]}]
    s = state.TrackStore(tmp_path / "t", lambda stem: init(notes=notes))
    assert s.view("a")["notes"] == [{"id": "n1", "text": "from main", "range": [1.0, 2.0]}]
    assert s.doc("a")["notes"] == notes
    s.reset("a", init(notes=[{"text": "reverted", "range": None}]))
    assert s.view("a")["notes"] == [{"id": "r1n1", "text": "reverted", "range": None}]


def test_a_state_from_before_notes_loads(tmp_path):
    s = state.TrackStore(tmp_path / "t", lambda stem: init())
    s.view("a")
    s._save(s._load("a"))
    raw = json.loads((tmp_path / "t" / "a.json").read_text())
    raw.pop("notes")
    (tmp_path / "t" / "a.json").write_text(json.dumps(raw))
    s2 = state.TrackStore(tmp_path / "t", lambda stem: init())
    assert s2.view("a")["notes"] == [] and "notes" not in s2.doc("a")


# --- section markers ---------------------------------------------------------------------------


def test_section_operations(store):
    rev = apply(store, {"op": "section_add", "id": "tab-aaaa-s1", "time": 4.00004, "type": "drop"},
                {"op": "section_add", "id": "tab-aaaa-s2", "time": 1.0, "type": None},
                {"op": "section_add", "id": "tab-aaaa-s3", "time": 8.0, "type": "outro"})
    assert rev == 3 and store.edited_since_base("a")
    v = store.view("a")
    assert v["sections"] == [{"id": "tab-aaaa-s2", "time": 1.0, "type": None},  # sorted by time
                             {"id": "tab-aaaa-s1", "time": 4.0, "type": "drop"},
                             {"id": "tab-aaaa-s3", "time": 8.0, "type": "outro"}]
    assert v["sections_reviewed"] is False
    apply(store, {"op": "section_move", "id": "tab-aaaa-s1", "time": 4.5}, {"op": "section_type", "id": "tab-aaaa-s2", "type": "intro"},
          {"op": "section_type", "id": "tab-aaaa-s3", "type": None}, {"op": "sections_reviewed", "on": True})
    v = store.view("a")
    assert [(m["time"], m["type"]) for m in v["sections"]] == [(1.0, "intro"), (4.5, "drop"), (8.0, None)]
    assert v["sections_reviewed"] is True
    apply(store, {"op": "section_del", "id": "tab-aaaa-s3"}, {"op": "section_add", "id": "tab-aaaa-s1", "time": 5.0, "type": "breakdown"})
    assert [(m["id"], m["time"], m["type"]) for m in store.view("a")["sections"]] == [
        ("tab-aaaa-s2", 1.0, "intro"), ("tab-aaaa-s1", 5.0, "breakdown")]  # an existing id: moved and retyped
    rev = store.view("a")["rev"]
    # nothing changes: a deleted marker, the same type, the same place, the flag as it is
    assert apply(store, {"op": "section_del", "id": "tab-aaaa-s3"}, {"op": "section_move", "id": "tab-aaaa-s3", "time": 2.0},
                 {"op": "section_type", "id": "tab-aaaa-s2", "type": "intro"}, {"op": "section_move", "id": "tab-aaaa-s1", "time": 5.0},
                 {"op": "sections_reviewed", "on": True}) == rev
    doc = store.doc("a")
    assert doc["sections"] == [{"time": 1.0, "type": "intro"}, {"time": 5.0, "type": "breakdown"}]
    assert doc["sections_reviewed"] is True and len(doc["onsets"]) == 3  # the drums are untouched
    assert labelcheck.check_sections(doc["sections"], DUR) == []
    text = store.text("a")
    assert '  "sections_reviewed": true,\n' in text
    assert '  "sections": [\n    {"time": 1.0, "type": "intro"},\n    {"time": 5.0, "type": "breakdown"}\n  ],\n  "onsets"' in text


def test_section_ops_from_two_pages(store):
    apply(store, {"op": "section_add", "id": "tab-aaaa-s1", "time": 2.0, "type": None}, tab="tab-aaaa")
    apply(store, {"op": "section_type", "id": "tab-aaaa-s1", "type": "build"}, tab="tab-bbbb")
    apply(store, {"op": "section_move", "id": "tab-aaaa-s1", "time": 3.0}, tab="tab-aaaa")
    assert [(m["time"], m["type"]) for m in store.view("a")["sections"]] == [(3.0, "build")]  # both edits land
    ops = store.since("a", 0)["ops"]
    assert [(by, op["op"]) for _, by, op in ops] == [("tab-aaaa", "section_add"), ("tab-bbbb", "section_type"),
                                                     ("tab-aaaa", "section_move")]
    assert ops[0][2] == {"op": "section_add", "id": "tab-aaaa-s1", "time": 2.0, "type": None}


def test_section_reviewed_alone_and_unmarking(store):
    """The flag is its own edit: a track with no markers can be marked (the owner says there are none)."""
    apply(store, {"op": "sections_reviewed", "on": True})
    doc = store.doc("a")
    assert doc["sections_reviewed"] is True and doc["sections"] == [] and doc["complete"] is False
    apply(store, {"op": "sections_reviewed", "on": False})
    assert store.view("a")["sections_reviewed"] is False
    assert "sections" not in store.doc("a") and "sections_reviewed" not in store.doc("a")  # back to no keys
    assert "section" not in store.text("a")


def test_no_markers_leaves_the_file_as_it_was(store):
    """A track nobody marks sections on writes exactly the file it wrote before markers existed."""
    apply(store, {"op": "move", "id": "h1", "time": 1.01})
    before = store.text("a")
    apply(store, {"op": "section_add", "id": "s-1", "time": 2.0, "type": "drop"})
    assert store.text("a") != before
    apply(store, {"op": "section_del", "id": "s-1"})
    assert store.text("a") == before and "section" not in before


def test_two_markers_at_one_time_publish_as_one(store):
    """Two pages putting a marker on the same bar at once: the file has one per time (a typed one wins)."""
    apply(store, {"op": "section_add", "id": "s-a", "time": 4.0, "type": None},
          {"op": "section_add", "id": "s-b", "time": 4.0, "type": "drop"},
          {"op": "section_add", "id": "s-c", "time": 6.0, "type": "outro"},
          {"op": "section_add", "id": "s-d", "time": 6.0, "type": "build"})
    assert len(store.view("a")["sections"]) == 4  # the state keeps both (each page can still edit its own)
    doc = store.doc("a")
    assert doc["sections"] == [{"time": 4.0, "type": "drop"}, {"time": 6.0, "type": "build"}]
    assert labelcheck.check_schema(doc, "a", SHA, DUR) == []


@pytest.mark.parametrize("op", [
    {"op": "section_add", "id": "s-x", "time": 1.0, "type": "verse"},
    {"op": "section_add", "id": "s-x", "time": 1.0, "type": "Drop"},
    {"op": "section_add", "id": "s-x", "time": 1.0, "type": ["drop"]},
    {"op": "section_add", "id": "s-x", "time": 1.0},  # no type key (null must be said)
    {"op": "section_add", "id": "s-x", "type": "drop"},  # no time
    {"op": "section_add", "id": "s-x", "time": -0.1, "type": None},
    {"op": "section_add", "id": "s-x", "time": DUR + 5, "type": None},
    {"op": "section_add", "id": "s-x", "time": "1.0", "type": None},
    {"op": "section_add", "id": "s-x", "time": True, "type": None},
    {"op": "section_add", "id": "s-x", "time": float("nan"), "type": None},
    {"op": "section_add", "id": "s x", "time": 1.0, "type": None},
    {"op": "section_add", "id": 5, "time": 1.0, "type": None},
    {"op": "section_move", "id": "s-x"},
    {"op": "section_move", "id": "s-x", "time": DUR + 5},
    {"op": "section_type", "id": "s-x"},
    {"op": "section_type", "id": "s-x", "type": "chorus"},
    {"op": "section_del"},
    {"op": "sections_reviewed"},
    {"op": "sections_reviewed", "on": "yes"},
    {"op": "sections_reviewed", "on": 1},
    {"op": "section_rename", "id": "s-x", "type": "drop"},
])
def test_bad_section_operations_are_refused(store, op):
    with pytest.raises(state.OpError):
        apply(store, op)
    assert store.view("a")["rev"] == 0


def test_a_bad_section_op_refuses_the_whole_batch(store):
    with pytest.raises(state.OpError):
        apply(store, {"op": "section_add", "id": "s-1", "time": 1.0, "type": "drop"}, {"op": "del", "id": "h1"},
              {"op": "section_add", "id": "s-2", "time": 2.0, "type": "verse"})
    v = store.view("a")
    assert v["rev"] == 0 and v["sections"] == [] and len(v["onsets"]) == 3


def test_section_cap(store):
    n = labelcheck.MAX_SECTIONS
    apply(store, *[{"op": "section_add", "id": f"s-{i}", "time": round(i * 0.04, 4), "type": None} for i in range(n)])
    with pytest.raises(state.OpError, match="at most"):
        apply(store, {"op": "section_add", "id": "s-extra", "time": 9.9, "type": None})
    apply(store, {"op": "section_add", "id": "s-0", "time": 9.9, "type": "outro"})  # an existing id: a move, not a new one
    apply(store, {"op": "section_del", "id": "s-1"}, {"op": "section_add", "id": "s-new", "time": 9.95, "type": None})
    assert len(store.view("a")["sections"]) == n
    assert labelcheck.check_sections(store.doc("a")["sections"], DUR) == []


def test_sections_from_the_human_file_and_a_reset(tmp_path):
    secs = [{"time": 0.0, "type": "intro"}, {"time": 4.0, "type": None}]
    s = state.TrackStore(tmp_path / "t", lambda stem: init(sections=secs, sections_reviewed=True))
    v = s.view("a")
    assert v["sections"] == [{"id": "s1", "time": 0.0, "type": "intro"}, {"id": "s2", "time": 4.0, "type": None}]
    assert v["sections_reviewed"] is True and not v["edited"]
    assert s.doc("a")["sections"] == secs and s.doc("a")["sections_reviewed"] is True
    s.reset("a", init(sections=[{"time": 2.0, "type": "drop"}]))  # main's version (sections not reviewed there)
    v = s.view("a")
    assert v["sections"] == [{"id": "r1s1", "time": 2.0, "type": "drop"}] and v["sections_reviewed"] is False
    # a page on the old generation: its ops name markers that no longer exist and change nothing
    assert s.apply("a", [{"op": "section_del", "id": "s1"}, {"op": "section_type", "id": "s2", "type": "drop"}],
                   "tab-aaaa", SHA, DUR, DUR) == 1


def test_a_state_from_before_sections_loads(tmp_path):
    s = state.TrackStore(tmp_path / "t", lambda stem: init())
    s.view("a")
    s._save(s._load("a"))
    raw = json.loads((tmp_path / "t" / "a.json").read_text())
    raw.pop("sections")
    raw.pop("sections_reviewed")
    (tmp_path / "t" / "a.json").write_text(json.dumps(raw))
    s2 = state.TrackStore(tmp_path / "t", lambda stem: init())
    v = s2.view("a")
    assert v["sections"] == [] and v["sections_reviewed"] is False and "sections" not in s2.doc("a")
    s2.apply("a", [{"op": "section_add", "id": "s-1", "time": 1.0, "type": "intro"}], "tab-aaaa", SHA, DUR, DUR)
    assert s2.doc("a")["sections"] == [{"time": 1.0, "type": "intro"}]


# --- minor hits (the owner's "minor": true; blinky-corpus drum_scoring treats them as don't-care) -----------


def test_minor_operations(store, edm):
    """The minor op flags a hit; move and retype keep the flag; an add can carry it (a paste, an undone delete)."""
    rev = apply(store, {"op": "minor", "id": "h2", "on": True}, {"op": "move", "id": "h2", "time": 1.375},
                {"op": "add", "id": "p-1", "time": 3.0, "type": "snare", "minor": True},
                {"op": "add", "id": "p-2", "time": 4.0, "type": "kick", "minor": False},
                {"op": "minor", "id": "h1", "on": False})  # already not minor: no revision
    assert rev == 4
    v = store.view("a")
    assert [(o["id"], o["time"], o["type"], o.get("minor")) for o in v["onsets"]] == [
        ("h1", 1.0, "kick", None), ("h2", 1.375, "snare", True), ("h3", 2.0, "kick", None),
        ("p-1", 3.0, "snare", True), ("p-2", 4.0, "kick", None)]
    assert store.since("a", 0)["ops"][0][2] == {"op": "minor", "id": "h2", "on": True}
    assert store.since("a", 0)["ops"][3][2] == {"op": "add", "id": "p-2", "time": 4.0, "type": "kick"}  # false: left out
    apply(store, {"op": "type", "id": "h2", "type": "kick"}, {"op": "minor", "id": "p-1", "on": False})
    v = store.view("a")
    assert [(o["id"], o.get("minor")) for o in v["onsets"] if o.get("minor")] == [("h2", True)]
    apply(store, {"op": "review", "a": 0, "b": DUR, "on": True})
    doc = json.loads(store.text("a"))
    assert {"time": 1.375, "type": "kick", "minor": True} in doc["onsets"]
    assert sum(1 for o in doc["onsets"] if "minor" in o) == 1
    sha_a = labelcheck.file_sha256(edm / "a.mp3")
    assert labelcheck.check_schema({**doc, "audio_sha256": sha_a}, "a", sha_a, DUR) == []
    assert '"type": "kick", "minor": true}' in store.text("a")


@pytest.mark.parametrize("op", [{"op": "minor", "id": "h1"}, {"op": "minor", "id": "h1", "on": 1},
                                {"op": "minor", "id": "bad id", "on": True},
                                {"op": "add", "id": "n1", "time": 1.0, "type": "kick", "minor": "yes"}])
def test_bad_minor_operations_are_refused(store, op):
    with pytest.raises(state.OpError):
        apply(store, op)


def test_a_track_without_minor_hits_writes_the_file_as_before(store):
    apply(store, {"op": "minor", "id": "h1", "on": True}, {"op": "minor", "id": "h1", "on": False})
    assert "minor" not in store.text("a")


def test_two_hits_at_one_time_publish_minor_only_if_both_are(store):
    apply(store, {"op": "add", "id": "n1", "time": 1.0, "type": "kick", "minor": True})  # beside h1, not minor
    assert json.loads(store.text("a"))["onsets"][0] == {"time": 1.0, "type": "kick"}
    apply(store, {"op": "minor", "id": "h1", "on": True})
    assert json.loads(store.text("a"))["onsets"][0] == {"time": 1.0, "type": "kick", "minor": True}


def test_minor_hits_from_the_human_file_and_a_reset(tmp_path):
    s = state.TrackStore(tmp_path / "t", lambda stem: {**init(), "onsets": [
        {"time": 1.0, "type": "kick"}, {"time": 1.4, "type": "snare", "minor": True}]})
    assert [(o["time"], o.get("minor")) for o in s.view("a")["onsets"]] == [(1.0, None), (1.4, True)]
    s.reset("a", {**init(), "onsets": [{"time": 2.0, "type": "snare", "minor": True}]})
    assert s.view("a")["onsets"][0]["minor"] is True


def test_a_state_from_before_minor_hits_loads(tmp_path):
    s = state.TrackStore(tmp_path / "t", lambda stem: init())
    s.view("a")
    s._save(s._load("a"))
    raw = json.loads((tmp_path / "t" / "a.json").read_text())
    raw["hits"] = {k: v[:2] for k, v in raw["hits"].items()}  # [time, type], as saved before
    (tmp_path / "t" / "a.json").write_text(json.dumps(raw))
    s2 = state.TrackStore(tmp_path / "t", lambda stem: init())
    assert all("minor" not in o for o in s2.view("a")["onsets"])
    s2.apply("a", [{"op": "minor", "id": "h2", "on": True}, {"op": "move", "id": "h1", "time": 1.1}],
             "tab-aaaa", SHA, DUR, DUR)
    assert [o.get("minor") for o in s2.view("a")["onsets"]] == [None, True, None]

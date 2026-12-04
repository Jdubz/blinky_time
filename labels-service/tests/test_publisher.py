"""hosted.Publication: the service offers the edited tracks (GET /api/export) to blinky-corpus's
scheduled workflow, which publishes them; the service notices them landing on main and adopts
outside changes. A local bare repository stands in for GitHub's blinky-corpus."""

from __future__ import annotations

import io
import json
import threading
import urllib.request

import pytest
from conftest import DUR, KICKS, SNARES, git, sha

import hosted
import server as srv
from labelcheck import dumps_doc

A = "edm/drums_human/a.drums.json"
B = "edm/drums_human/b.drums.json"


def first_id(env, stem, i=0):
    return env.app.store.view(stem)["onsets"][i]["id"]


class Env:
    def __init__(self, tmp_path, edm, **kw):
        self.log = io.StringIO()
        jl = hosted.JsonLog(self.log)
        src = edm.parent
        git(src, "init", "-q", "-b", "main")
        git(src, "add", "-A")
        git(src, "commit", "-qm", "corpus")
        self.origin = tmp_path / "origin.git"
        git(tmp_path, "clone", "-q", "--bare", str(src), str(self.origin))
        self.work = tmp_path / "work"
        git(tmp_path, "clone", "-q", str(self.origin), str(self.work))
        co = hosted.Checkout(tmp_path / "co", self.origin.as_uri(), log=jl)
        co.ensure()
        self.pub = hosted.Publication(co, tmp_path / "state" / "publication.json",
                                      **{"quiet_s": 0, **kw}, log=jl)
        self.app = srv.App(srv.Corpus(co.root / "edm"), tmp_path / "state", publisher=self.pub,
                           checkout=co, hosted_mode=True, log=jl)
        self.edm = co.root / "edm"

    def edit(self, stem, *ops):
        return self.app.store.apply(stem, list(ops), "tab-aaaa", srv.Corpus(self.edm).audio_sha256(stem), DUR, DUR)

    def events(self, name):
        return [e for e in map(json.loads, self.log.getvalue().splitlines()) if e["event"] == name]

    def push_to_main(self, files, msg="change on main"):
        git(self.work, "pull", "-q", "origin", "main")
        for rel, text in files.items():
            (self.work / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.work / rel).write_text(text)
        git(self.work, "add", "-A")
        git(self.work, "commit", "-qm", msg)
        git(self.work, "push", "-q", "origin", "HEAD:main")

    def publish(self):
        """What blinky-corpus's labels-sync workflow does: the export, merged into main."""
        out = self.app.export()
        assert out["ready"] and out["tracks"]
        self.push_to_main(out["tracks"], "labels: drum reviewer autosave")
        return out


@pytest.fixture
def env(tmp_path, edm):
    return Env(tmp_path, edm)


def human(edm, stem, kicks):
    return dumps_doc({"schema": 1, "track": stem, "audio_sha256": sha(edm / f"{stem}.mp3"), "duration": DUR,
                      "started_from": {"source": "drums_adtof"}, "reviewed_ranges": [], "complete": False,
                      "onsets": [{"time": t, "type": "kick"} for t in kicks] + [{"time": t, "type": "snare"} for t in SNARES],
                      "updated": "2026-11-26T00:00:00+00:00"})


def test_nothing_to_export_until_someone_edits(env):
    env.app.store.view("a")
    assert env.app.export() == {"ready": False, "tracks": {}, "held": {}}


def test_the_export_is_every_edited_track(env):
    env.edit("a", {"op": "del", "id": "h1"})
    env.edit("b", {"op": "review", "a": 0, "b": 3, "on": True})
    out = env.app.export()
    assert out["ready"] and sorted(out["tracks"]) == [A, B] and out["held"] == {}
    doc = json.loads(out["tracks"][A])
    assert len(doc["onsets"]) == 18 and doc["complete"] is False  # partial progress is offered
    assert env.app.status("a")["unpublished"] is True


def test_ready_once_quiet_or_after_max_wait(tmp_path, edm):
    e = Env(tmp_path, edm, quiet_s=1000, max_wait_s=1000)
    e.edit("a", {"op": "del", "id": "h1"})
    out = e.app.export()
    assert not out["ready"] and out["tracks"]  # someone is still editing
    e.pub.max_wait_s = 0
    assert e.app.export()["ready"]


def test_published_once_it_lands(env):
    env.edit("a", {"op": "del", "id": "h1"})
    env.publish()
    env.app.tick()
    st = env.app.status("a")
    assert st["unpublished"] is False and st["published"] and env.events("published")
    assert env.app.export()["tracks"] == {}  # nothing left to offer
    env.edit("a", {"op": "del", "id": "h2"})
    assert list(env.app.export()["tracks"]) == [A]


def test_edits_after_a_publish_survive(env):
    """Main still holding what we last published is ours: new edits on top of it stay and follow."""
    env.edit("a", {"op": "del", "id": "h1"})
    env.publish()
    env.app.tick()
    env.edit("a", {"op": "del", "id": "h2"})
    env.app.tick()
    env.app.tick()
    assert not env.events("adopted_main") and len(env.app.store.view("a")["onsets"]) == 17
    assert list(env.app.export()["tracks"]) == [A]
    env.publish()
    env.app.tick()
    env.edit("a", {"op": "del", "id": "h3"})  # and again after a second publish
    env.app.tick()
    assert not env.events("adopted_main") and len(env.app.store.view("a")["onsets"]) == 16


def test_an_older_version_landing_is_not_an_outside_change(env):
    env.edit("a", {"op": "del", "id": "h1"})
    out = env.app.export()
    env.edit("a", {"op": "del", "id": "h2"})  # more edits while the batch is merging
    env.push_to_main(out["tracks"])  # the older version lands
    env.app.tick()
    assert not env.events("adopted_main") and len(env.app.store.view("a")["onsets"]) == 17


def test_an_outside_change_on_main_wins(env):
    env.edit("c", {"op": "del", "id": "h1"})
    env.push_to_main({"edm/drums_human/c.drums.json": human(env.edm, "c", KICKS[:9])}, "the owner's fix")
    rev = env.app.store.view("c")["rev"]
    env.app.tick()
    assert env.events("adopted_main") and env.app.store.since("c", rev)["reset"]
    assert len(env.app.store.view("c")["onsets"]) == 18 and not env.app.store.edited_since_base("c")


def test_edits_after_an_adopt_survive(env):
    """After a track takes main's version, editing it again must not make it adopt again."""
    env.edit("c", {"op": "del", "id": "h1"})
    env.push_to_main({"edm/drums_human/c.drums.json": human(env.edm, "c", KICKS[:9])}, "the owner's fix")
    env.app.tick()
    env.edit("c", {"op": "del", "id": first_id(env, "c")})  # the state's current ids (a new generation)
    env.app.tick()
    env.app.tick()
    assert len(env.events("adopted_main")) == 1 and len(env.app.store.view("c")["onsets"]) == 17
    assert list(env.app.export()["tracks"]) == ["edm/drums_human/c.drums.json"]
    # and a later outside change still wins
    env.push_to_main({"edm/drums_human/c.drums.json": human(env.edm, "c", KICKS[:8])}, "another fix")
    env.app.tick()
    assert len(env.events("adopted_main")) == 2 and len(env.app.store.view("c")["onsets"]) == 17


def test_a_track_that_started_from_main_is_not_overwritten_by_it(env):
    env.push_to_main({A: human(env.edm, "a", KICKS)}, "a human file")
    env.app.tick()
    assert env.app.store.view("a")["seed"] == "human"
    env.edit("a", {"op": "del", "id": "h1"})
    env.app.tick()
    assert not env.events("adopted_main") and list(env.app.export()["tracks"]) == [A]


def test_reverting_a_published_batch_sticks(env):
    """A revert on main is adopted, not offered again: for a track that started from main's human
    file (the revert restores it) and for one that started from a seed (it deletes the file)."""
    env.push_to_main({A: human(env.edm, "a", KICKS)}, "a human file")
    env.app.tick()
    env.edit("a", {"op": "del", "id": "h1"})
    env.edit("b", {"op": "del", "id": "h1"})
    env.publish()
    env.app.tick()
    head = git(env.work, "rev-parse", "HEAD").strip()
    git(env.work, "revert", "--no-edit", head)
    git(env.work, "push", "-q", "origin", "HEAD:main")
    env.app.tick()
    adopted = {e["path"]: e.get("deleted", False) for e in env.events("adopted_main")}
    assert adopted == {A: False, B: True}
    assert len(env.app.store.view("a")["onsets"]) == 19 and env.app.store.view("b")["seed"] == "drums_adtof"
    assert env.app.export()["tracks"] == {}, "the reverted labels must not be offered again"
    env.edit("a", {"op": "del", "id": first_id(env, "a")})  # editing after the revert works
    env.app.tick()
    assert len(env.events("adopted_main")) == 2 and len(env.app.store.view("a")["onsets"]) == 18


def test_reverting_a_later_batch_sticks(env):
    """A revert of the second batch goes back to the first batch's version, which we exported too:
    that's a revert (adopted), not our older version landing late."""
    env.edit("a", {"op": "del", "id": "h1"})
    env.publish()
    env.app.tick()
    env.edit("a", {"op": "del", "id": "h2"})
    env.publish()
    env.app.tick()
    head = git(env.work, "rev-parse", "HEAD").strip()
    git(env.work, "revert", "--no-edit", head)
    git(env.work, "push", "-q", "origin", "HEAD:main")
    env.app.tick()
    assert len(env.events("adopted_main")) == 1 and len(env.app.store.view("a")["onsets"]) == 18
    assert env.app.export()["tracks"] == {}, "the reverted batch must not be offered again"


def test_deleting_the_file_a_state_started_from_wins(env):
    """The owner deletes a human file (a labels-override revert) while people have unpublished edits
    on top of it: main wins, as for any outside change. The track goes back to its seed and the
    deleted file isn't offered again."""
    env.push_to_main({A: human(env.edm, "a", KICKS)}, "a human file")
    env.app.tick()
    env.edit("a", {"op": "del", "id": "h1"})  # edited, not yet published
    git(env.work, "pull", "-q", "origin", "main")
    git(env.work, "rm", "-q", A)
    git(env.work, "commit", "-qm", "the owner deletes it")
    git(env.work, "push", "-q", "origin", "HEAD:main")
    env.app.tick()
    assert [e.get("deleted") for e in env.events("adopted_main")] == [True]
    assert env.app.store.view("a")["seed"] == "drums_adtof" and not env.app.store.edited_since_base("a")
    assert env.app.export()["tracks"] == {}, "the deleted file must not be offered again"


def test_one_unreadable_track_does_not_stop_publishing(env):
    """A track whose new file on main can't be loaded (here: made against other audio) is logged;
    the other tracks still refresh and land."""
    env.app.store.view("a")  # opened, unedited: it follows main
    env.edit("b", {"op": "del", "id": "h1"})
    out = env.app.export()
    bad = json.loads(human(env.edm, "a", KICKS))
    bad["audio_sha256"] = "0" * 64
    env.push_to_main({**out["tracks"], A: dumps_doc(bad)}, "b's batch, and a broken file for a")
    env.app.tick()
    assert env.app.status("b")["published"] and env.events("published")
    assert any(e.get("stem") == "a" for e in env.events("tick_failed"))


def test_a_held_track_says_so(env):
    """A track the label checks refuse never publishes until it's fixed: its status says so (the
    page shows it), instead of "publishing soon" forever."""
    env.edit("a", {"op": "note_add", "id": "tab-aaaa-n1", "text": "fine", "range": None})
    env.app.store._load("a")["notes"]["tab-aaaa-n1"]["text"] = "smuggled\u202e"  # past the op checks somehow
    assert env.app.status("a")["held"] is None  # not known before an export
    env.app.export()
    st = env.app.status("a")
    assert st["unpublished"] and any("control or format" in p for p in st["held"])
    env.edit("a", {"op": "note_del", "id": "tab-aaaa-n1"})
    out = env.app.export()
    assert list(out["tracks"]) == [A] and env.app.status("a")["held"] is None


def test_an_opened_track_follows_main_until_someone_edits_it(env):
    env.app.store.view("a")  # opened: its state starts from the seed
    env.push_to_main({A: human(env.edm, "a", KICKS[:9])}, "a human file lands from elsewhere")
    env.app.tick()
    v = env.app.store.view("a")
    assert v["seed"] == "human" and len(v["onsets"]) == 18 and env.events("refreshed_from_main")
    env.edit("a", {"op": "del", "id": first_id(env, "a")})
    env.app.tick()
    assert not env.events("adopted_main") and len(env.app.store.view("a")["onsets"]) == 17


def test_the_human_review_is_trusted(env):
    # the seeds can be far off: a review that deletes most of their hits publishes like any other
    ids = [o["id"] for o in env.app.store.view("a")["onsets"]]
    env.edit("a", *({"op": "del", "id": i} for i in ids[:15]))  # deletes 15 of 19
    out = env.app.export()
    assert list(out["tracks"]) == [A] and out["held"] == {} and not env.events("publish_refused")


def test_notes_are_published_with_the_labels(env):
    env.edit("a", {"op": "note_add", "id": "tab-aaaa-n1", "text": "snares under the sweep all dropped", "range": [1.0, 4.0]})
    out = env.publish()  # a notes-only edit is an edit: the track's file carries them
    assert json.loads(out["tracks"][A])["notes"] == [{"text": "snares under the sweep all dropped", "range": [1.0, 4.0]}]
    assert len(json.loads(out["tracks"][A])["onsets"]) == 19
    env.app.tick()
    assert env.app.status("a")["unpublished"] is False and env.app.export()["tracks"] == {}
    env.edit("a", {"op": "note_del", "id": "tab-aaaa-n1"})
    assert "notes" not in json.loads(env.app.export()["tracks"][A])  # deleting the last one drops the key


def test_sections_are_published_with_the_labels(env):
    env.edit("a", {"op": "section_add", "id": "tab-aaaa-s1", "time": 4.0, "type": "drop"},
             {"op": "section_add", "id": "tab-aaaa-s2", "time": 0.0, "type": "intro"})
    out = env.publish()  # a markers-only edit is an edit: the track's file carries them
    doc = json.loads(out["tracks"][A])
    assert doc["sections"] == [{"time": 0.0, "type": "intro"}, {"time": 4.0, "type": "drop"}]
    assert doc["sections_reviewed"] is False and len(doc["onsets"]) == 19 and out["held"] == {}
    env.app.tick()
    assert env.app.status("a")["unpublished"] is False and env.app.export()["tracks"] == {}
    env.edit("a", {"op": "sections_reviewed", "on": True})  # the flag alone publishes too
    out = env.publish()
    assert json.loads(out["tracks"][A])["sections_reviewed"] is True
    env.app.tick()
    assert env.app.export()["tracks"] == {}
    env.edit("a", {"op": "sections_reviewed", "on": False}, {"op": "section_del", "id": "tab-aaaa-s1"},
             {"op": "section_del", "id": "tab-aaaa-s2"})
    doc = json.loads(env.app.export()["tracks"][A])  # deleting the last marker (unreviewed) drops both keys
    assert "sections" not in doc and "sections_reviewed" not in doc


def test_main_with_sections_is_adopted(env):
    """A file on main with markers (an owner's fix, or the published batch) is what an unedited track opens with."""
    text = human(env.edm, "a", KICKS[:9])
    doc = json.loads(text)
    doc.update(sections_reviewed=True, sections=[{"time": 1.0, "type": "intro"}, {"time": 5.0, "type": "breakdown"}])
    doc["onsets"].sort(key=lambda o: (o["time"], o["type"]))  # as the service writes them
    env.app.store.view("a")
    env.push_to_main({A: dumps_doc(doc)}, "a human file with sections lands from elsewhere")
    env.app.tick()
    v = env.app.store.view("a")
    assert [(m["time"], m["type"]) for m in v["sections"]] == [(1.0, "intro"), (5.0, "breakdown")] and v["sections_reviewed"]
    assert env.app.store.text("a") == dumps_doc(doc) and not v["edited"]  # round-trips byte for byte


def test_a_bad_section_is_held_back(env):
    env.edit("a", {"op": "section_add", "id": "tab-aaaa-s1", "time": 4.0, "type": "drop"})
    env.app.store._load("a")["sections"]["tab-aaaa-s1"][1] = "chorus"  # past the op checks somehow
    out = env.app.export()
    assert out["tracks"] == {} and any("type must be one of" in p for p in out["held"][A])


def test_a_bad_note_is_held_back(env):
    env.edit("a", {"op": "note_add", "id": "tab-aaaa-n1", "text": "fine", "range": None})
    env.app.store._load("a")["notes"]["tab-aaaa-n1"]["text"] = "smuggled\u202e"  # past the op checks somehow
    out = env.app.export()
    assert out["tracks"] == {} and any("control or format" in p for p in out["held"][A])


def test_export_over_http(env):
    env.edit("a", {"op": "del", "id": "h1"})
    s = srv.make_server(env.app, "127.0.0.1", 0)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{s.server_address[1]}/api/export", timeout=10) as r:
            out = json.loads(r.read())
        assert out["ready"] and list(out["tracks"]) == [A]
    finally:
        s.shutdown()
        s.server_close()


def test_the_export_has_its_own_rate_limit(env):
    """GET /api/export is public and runs the label checks on every edited track: one client can't
    make it cost much (labels-sync pulls it once per run)."""
    env.app.limiter = hosted.RateLimiter({**srv.DEFAULT_LIMITS, "export": (2, 3600.0)})
    env.edit("a", {"op": "del", "id": "h1"})
    env.app.export(ip="client-1")
    env.app.export(ip="client-1")
    with pytest.raises(srv.ApiError) as e:
        env.app.export(ip="client-1")
    assert e.value.status == 429 and env.app.export(ip="client-2")["tracks"]


def test_state_survives_a_restart(env, tmp_path):
    env.edit("a", {"op": "del", "id": "h1"})
    env.publish()
    env.app.tick()
    again = hosted.Publication(env.app.checkout, tmp_path / "state" / "publication.json")
    assert A in again.st["published"]


def test_no_credential_anywhere():
    src = (srv.STATIC_DIR / "server.py").read_text() + (srv.STATIC_DIR / "hosted.py").read_text()
    for word in ("DEPLOY_KEY", "GITHUB_TOKEN", "ssh://", "Authorization"):
        assert word not in src, word

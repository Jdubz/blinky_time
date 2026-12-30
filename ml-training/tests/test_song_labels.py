"""scripts/song_labels.py: which songs, in what order, their next step, and the labelling job's inputs."""

from __future__ import annotations

import hashlib
import sys
from pathlib import Path

import pytest

ML = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ML))

from scripts import song_labels as L


def _row(source: str, i, name: str) -> dict:
    return {"source": source, "id": i, "file": name, "duration": 200, "sha256": hashlib.sha256(f"{source}{i}".encode()).hexdigest()}


def test_songs_come_balanced_by_style_without_the_excluded_or_undownloaded():
    sel = [{"source": "fma", "id": i, "style": s} for i, s in ((1, "dnb"), (2, "dnb"), (3, "house"), (4, "house"), (5, "dnb"))]
    sel.append({"source": "jamendo", "id": "track_9", "style": "trance"})
    rows = {("fma", str(i)): _row("fma", i, f"{i:06d}.mp3") for i in (1, 2, 3, 4)}
    rows[("jamendo", "track_9")] = _row("jamendo", "track_9", "9.low.mp3")
    got = L.in_order(sel, rows, {"fma-000004": "a test track"})
    assert [s["song"] for s in got] == ["fma-000001", "fma-000003", "jamendo-9", "fma-000002"]
    rows[("fma", "3")]["duration"] = L.MAX_SECONDS + 1  # past what the labeller's network takes
    assert [s["song"] for s in L.in_order(sel, rows, {})] == ["fma-000001", "fma-000004", "jamendo-9", "fma-000002"]


def test_each_song_has_one_next_step_and_a_new_method_relabels():
    todo = [{**_row("fma", i, f"{i}.mp3"), "song": f"fma-{i}"} for i in range(6)]
    ok = {"outcome": "succeeded", "audio": "inputs/u/x.mp3", "stems": {"drums": "blinky/stems/htdemucs/j/drums.wav"}}
    stems = {todo[1]["sha256"]: {"stems": ["drums"]}, todo[2]["sha256"]: ok, todo[3]["sha256"]: ok,
             todo[4]["sha256"]: ok, todo[5]["sha256"]: {"outcome": "failed", "stems": ["drums"]}}
    labels = [{"method": "m", "job_id": "j3", "songs": ["fma-3"]},
              {"method": "m", "job_id": "j4", "songs": ["fma-4"], "outcome": "succeeded"}]
    p = L.progress(todo, stems, labels, "m")
    assert {k: [s["song"] for s in v] for k, v in p.items()} == {
        "stem": ["fma-0"], "stem_running": ["fma-1"], "label": ["fma-2"], "label_running": ["fma-3"],
        "done": ["fma-4"], "failed": ["fma-5"]}
    assert [s["song"] for s in L.progress(todo, stems, labels, "changed")["label"]] == ["fma-2", "fma-3", "fma-4"]


def test_a_short_batch_waits_while_more_songs_are_coming():
    ready = [{"song": str(i)} for i in range(L.BATCH + 1)]
    assert [len(b) for b in L.batches(ready, True)] == [L.BATCH]
    assert [len(b) for b in L.batches(ready, False)] == [L.BATCH, 1]
    assert L.batches([], False) == [] == L.batches(ready[:3], True)


def test_the_job_sees_each_song_and_its_own_stem(tmp_path, monkeypatch):
    """The inputs staged as the platform stages them give the job the song ids, each with its own stem."""
    import adtof_corpus_job as J
    batch = [{"song": f"fma-{i}", "audio": f"inputs/u{i}/fma-{i}.mp3", "stem": f"blinky/stems/htdemucs/j{i}/drums.wav"}
             for i in range(L.BATCH)]
    inputs, args = L.label_inputs(batch)
    store = {b["audio"] for b in batch} | {b["stem"] for b in batch}
    for name, prefix in inputs.items():
        d = tmp_path / name
        for key in (k for k in store if k.startswith(prefix)):
            f = d / key[len(prefix):]
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(key)
        monkeypatch.setenv(f"SPARK_INPUT_{name.upper()}", str(d))
    rest = dict(a.removeprefix("--prefix=").split("=") for a in args)
    found = J.clips(J.input_dirs("SPARK_INPUT_AUDIO"), rest)
    stems = J.stem_index(J.input_dirs("SPARK_INPUT_STEMS"), rest)
    assert {i for i, _ in found} == {b["song"] for b in batch} == set(stems)
    for b in batch:
        assert stems[b["song"]].read_text() == b["stem"]


class _Client:
    def __init__(self, job: dict) -> None:
        self._job = job

    def job(self, _id: str) -> dict:
        return self._job


@pytest.mark.parametrize(("artifacts", "outcome"), [
    (["p/a.kick_weighted.json", "p/b.kick_weighted.json"], "succeeded"), (["p/a.kick_weighted.json"], "failed")])
def test_a_job_counts_only_if_it_published_every_song(tmp_path, artifacts, outcome):
    from blinky_server.spark.ledger import Ledger
    ledger = Ledger(tmp_path / "labels.jsonl")
    ledger.append({"idempotency_key": "k", "job_id": "j", "songs": ["a", "b"], "method": "m"})
    L.settle_labels(_Client({"state": "succeeded", "result": {"artifacts": artifacts}}), ledger)
    assert ledger.records()["k"]["outcome"] == outcome
    L.settle_labels(_Client({"state": "running"}), ledger)  # settled once: a later poll changes nothing
    assert ledger.records()["k"]["outcome"] == outcome


def test_a_song_that_changed_on_the_way_is_refused(monkeypatch):
    monkeypatch.setattr(L.subprocess, "run", lambda cmd, **k: Path(cmd[-1]).write_bytes(b"other"))
    with pytest.raises(SystemExit, match="is not the recorded"):
        L.upload(None, "h:d", {**_row("fma", 1, "1.mp3"), "song": "fma-1"})


def test_a_failed_job_is_retried_only_when_asked():
    todo = [{**_row("fma", 1, "1.mp3"), "song": "fma-1"}]
    stems = {todo[0]["sha256"]: {"outcome": "succeeded", "audio": "a", "stems": {"drums": "d"}}}
    labels = [{"method": "m", "job_id": "j", "songs": ["fma-1"], "outcome": "failed"}]
    assert L.progress(todo, stems, labels, "m")["failed"]
    assert L.progress(todo, stems, labels, "m", frozenset({"j"}))["label"]
    again = [*labels, {"method": "m", "job_id": "j2", "songs": ["fma-1"], "outcome": "failed"}]
    assert L.progress(todo, stems, again, "m", frozenset({"j"}))["failed"]  # the new job's failure stands


@pytest.fixture
def run(tmp_path, monkeypatch):
    """main() with its passes scripted: each entry is an error to raise or the code to return."""
    clock = [0.0]
    monkeypatch.setattr(L, "DIR", tmp_path)
    monkeypatch.setattr(L.S, "client", lambda: None)
    monkeypatch.setattr(L, "method_id", lambda: "m")
    monkeypatch.setattr(L.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(L.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))

    def go(passes, cmd="run"):
        it = iter(passes)

        def step(*_):
            x = next(it)
            if isinstance(x, Exception):
                raise x
            return x

        monkeypatch.setattr(L, "step", step)
        monkeypatch.setattr(sys, "argv", ["song_labels.py", cmd, "--songs", "h:d"])
        return L.main()

    return go


def test_the_run_rides_out_a_short_outage_and_gives_up_on_a_long_one(run):
    from blinky_server.spark.client import Refused, SparkError
    down = [SparkError("connection refused")]
    assert run([None, *down * 3, None, *down * 25, None, *down * 25, 0]) == 0  # each outage is timed from its own start
    with pytest.raises(SparkError):
        run(down * 40)
    with pytest.raises(Refused):
        run([Refused("400")])  # the API said no: asking again gets the same answer
    with pytest.raises(SparkError):
        run(down, "status")

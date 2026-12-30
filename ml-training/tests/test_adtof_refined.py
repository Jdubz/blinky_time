"""ADTOF refined labels (version 2): the decoder check, the generator record, the labels against
blinky-corpus's refine(), the Spark job's resume and preemption, and the code bundle.

Needs numpy and the corpus submodule (blinky_scoring.adtof_refine and edm/'s stored activations).
The real-model test needs adtof_pytorch and runs in the adtof-labeler CI job.
"""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

np = pytest.importorskip("numpy")

ML = Path(__file__).resolve().parents[1]
REPO = ML.parent
EDM = REPO / "corpus" / "edm"
sys.path.insert(0, str(ML))

from scripts import adtof_labels as A  # noqa: E402

TRACK = "trance-goa-mantra"


def stored_act(stem: str = TRACK) -> np.ndarray:
    path = EDM / "drums_adtof_act" / f"{stem}.npz"
    if not path.is_file():
        pytest.skip("corpus submodule not checked out")
    return np.load(path)["act"].astype(np.float32)


def test_labels_without_a_decoder_record_pass_the_check():
    A.check_decoder(None)
    A.check_decoder({"algorithm": "bandpass_onset_detect", "version": 1})
    A.check_decoder(A.GENERATOR)


def test_a_different_decoder_is_refused():
    here = {"function": "librosa.load", "librosa": "1.0.0", "soundfile": "0.13.1", "libsndfile": "libsndfile-1.2.2"}
    A.check_decoder({"decoder": dict(here)}, here)
    with pytest.raises(RuntimeError, match="encoder delay"):
        A.check_decoder({"decoder": {**here, "libsndfile": "libsndfile-1.0.31"}}, here)


def test_the_refined_generator_records_the_rule_and_the_decoder():
    refine = A.refine_module()
    dec = {"function": "librosa.load", "librosa": "x", "soundfile": "y", "libsndfile": "z"}
    g = A.generator_refined(refine, dec)
    assert g["version"] == 4 and g["algorithm"] == A.GENERATOR["algorithm"]
    assert g["params"] == A.GENERATOR["params"]  # the same model, weights and thresholds
    assert g["refine"]["automatic"] == ["teacher (kicks, songs with a grid)", "V2 (snares, gated songs)",
                                        "teacher (snares, songs with a grid that fail the gate)"]
    assert g["refine"]["version"] == refine.REFINE_VERSION
    assert g["refine"]["adapt"]["version"] == A.adapt_module().ADAPT_VERSION
    assert g["decoder"] == dec


def test_refined_labels_are_corpus_label_on_the_activations(monkeypatch):
    """With the model stubbed by edm/'s stored activations, the labels are adtof_adapt.label()'s, every
    change is recorded, and the decode is recorded."""
    pytest.importorskip("librosa")
    act = stored_act()
    monkeypatch.setattr(A, "activations", lambda path: act)
    monkeypatch.setattr(A, "stock_parity", lambda a, refine: {"stub": [0, 0, 0]})
    doc, got_act, stem_act = A.refined_labels(EDM / f"{TRACK}.mp3")
    import librosa

    adapt = A.adapt_module()
    r = adapt.label(act, librosa.load(str(EDM / f"{TRACK}.mp3"), sr=adapt.SR, mono=True)[0])
    snares = np.array([o["time"] for o in doc["onsets"] if o["type"] == "snare"])
    assert np.allclose(snares, np.round(r["labels"]["snare"], 4))
    assert doc["snare_count"] == len(r["labels"]["snare"]) and doc["kick_count"] == len(r["labels"]["kick"])
    assert all(o["weight"] == (0.0 if o["type"] == "hihat" else 1.0) for o in doc["onsets"])
    assert doc["refinement"]["changes"] == r["changes"] and doc["refinement"]["gated"] == r["gated"]
    assert doc["refinement"]["method"] == r["method"]
    assert doc["generator"]["version"] == 4 and doc["generator"]["decoder"]["function"] == "librosa.load"
    assert got_act is act and stem_act is None
    A.check_decoder(doc["generator"])  # labels made here pass prep's check here


def _job_env(tmp: Path, n: int) -> dict[str, str]:
    """Staged as the platform stages audio/00: the key prefix's "00" is stripped from each name."""
    audio = tmp / "inputs" / "audio"
    audio.mkdir(parents=True)
    for i in range(n):
        (audio / f"{i:04d}.mp3").write_bytes(b"not audio: refined_labels is stubbed")
    return {"SPARK_INPUT_AUDIO": str(audio), "SPARK_OUTPUT_LABELS": str(tmp / "out"),
            "SPARK_CHECKPOINT_DIR": str(tmp / "ckpt"), "SPARK_JOB_ID": "test"}


def _stub_labels(monkeypatch, calls: list[str], methods: dict[str, str] | None = None):
    """methods: a clip's refinement method by its staged name ("skipped": a silent clip, method v2)."""
    act = stored_act()
    refine = A.refine_module()

    def fake(path, stem=None):
        calls.append(path.stem)
        r = refine.refine(act)
        m = (methods or {}).get(path.stem, "v2")
        doc = {"onsets": [], "snare_count": len(r["labels"]["snare"]), "kick_count": 0, "skipped": m == "skipped",
               "refinement": {"gated": r["gated"], "grid": r["grid"], "v0_snare_count": len(r["v0_snare"]),
                              "method": "v2" if m == "skipped" else m,
                              "changes": r["changes"], "flags": r["flags"], "changed_share": r["changed_share"]},
               "stock_parity": {c: [5, 5, 5] for c in ("kick", "snare", "hihat")}}
        return doc, act, None
    monkeypatch.setattr(A, "refined_labels", fake)
    monkeypatch.setattr(A, "decoder_identity", lambda: {"function": "librosa.load", "stub": True})


def test_the_job_labels_every_clip_publishes_and_records_provenance(tmp_path, monkeypatch):
    import adtof_corpus_job as J
    calls: list[str] = []
    _stub_labels(monkeypatch, calls, {"0000": "v2", "0001": "teacher", "0002": "stock", "0003": "skipped"})
    for k, v in _job_env(tmp_path, 4).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(J, "_stop", False)
    assert J.main(["--prefix=audio=00"]) == 0
    out = tmp_path / "out"
    assert sorted(p.name for p in out.glob("*.kick_weighted.json")) == [f"00{i:04d}.kick_weighted.json" for i in range(4)]
    assert len(list(out.glob("*.act.npz"))) == 4
    z = np.load(out / "000000.act.npz")
    assert z["act"].dtype == np.float16 and int(z["fps"][0]) == 100
    prov = json.loads((out / "PROVENANCE.json").read_text())
    assert prov["generator"]["version"] == 4 and prov["generator"]["refine"]["adapt"]["module"] == "blinky_scoring.adtof_adapt"
    # the skipped (silent) clip counts as a clip, and in neither the methods nor the parity
    assert prov["summary"]["clips"] == 4 and prov["summary"]["skipped_silent"] == 1
    assert prov["summary"]["method"] == {"v2": 1, "teacher": 1, "stock": 1}
    assert prov["summary"]["stock_parity_matched_port_copy"]["snare"] == [15, 15, 15]
    assert calls == ["0000", "0001", "0002", "0003"]  # refined_labels sees the staged files


def test_sigterm_exits_42_after_the_clip_in_hand_and_the_rerun_resumes(tmp_path, monkeypatch):
    import adtof_corpus_job as J
    calls: list[str] = []
    _stub_labels(monkeypatch, calls)
    for k, v in _job_env(tmp_path, 3).items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(J, "_stop", True)  # SIGTERM arrived during the first clip
    assert J.main(["--prefix=audio=00"]) == J.PREEMPTED
    assert calls == ["0000"] and not (tmp_path / "out").exists()
    monkeypatch.setattr(J, "_stop", False)
    assert J.main(["--prefix=audio=00"]) == 0
    assert calls == ["0000", "0001", "0002"]  # the first clip is not labelled again


def test_a_job_without_its_inputs_refuses_to_start(tmp_path, monkeypatch):
    import adtof_corpus_job as J
    for k in list(os.environ):
        if k.startswith("SPARK_"):
            monkeypatch.delenv(k)
    with pytest.raises(SystemExit):
        J.main([])


def test_the_bundle_holds_the_job_its_scripts_and_blinky_scoring_and_is_reproducible(tmp_path):
    from scripts import adtof_corpus_submit as S
    if subprocess.run(["git", "status", "--porcelain", "--untracked-files=no", "--", "ml-training"],
                      cwd=REPO, capture_output=True, text=True).stdout.strip():
        pytest.skip("ml-training/ has uncommitted changes; the bundle is built from a commit")
    a = S.build_bundle(tmp_path / "a.tar.gz")
    b = S.build_bundle(tmp_path / "b.tar.gz")
    assert a["sha256"] == b["sha256"]
    with tarfile.open(fileobj=io.BytesIO((tmp_path / "a.tar.gz").read_bytes())) as t:
        names = set(t.getnames())
    assert {"adtof_corpus_job.py", "scripts/adtof_labels.py", "scripts/__init__.py",
            "blinky_scoring/adtof_refine.py"} <= names


def test_batch_keys_change_with_the_code_the_prefixes_and_the_options():
    from scripts import adtof_corpus_submit as S
    k = S.batch_key("a" * 64, ["01"], False, 0)
    assert k == S.batch_key("a" * 64, ["01"], False, 0)
    assert len({k, S.batch_key("b" * 64, ["01"], False, 0), S.batch_key("a" * 64, ["02"], False, 0),
                S.batch_key("a" * 64, ["01"], True, 0), S.batch_key("a" * 64, ["01"], False, 50)}) == 5


def test_real_adtof_refined_labels_match_the_stored_activations():
    """With the model itself: the activations it computes match edm/'s stored ones (the Spark transcribe
    engine's), and the copied picker matches adtof-pytorch's own pick for pick."""
    if not os.environ.get("BLINKY_REQUIRE_ADTOF"):
        pytest.importorskip("adtof_pytorch")
    doc, act, _ = A.refined_labels(EDM / f"{TRACK}.mp3")
    ref = stored_act()
    n = min(len(act), len(ref))
    assert abs(len(act) - len(ref)) <= 1
    assert float(np.max(np.abs(act[:n] - ref[:n]))) < 0.05  # float16 storage, CPU against the Spark's GPU
    refine = A.refine_module()
    for c in (refine.KICK, refine.SNARE):
        a, b = refine.stock(act)[c], refine.stock(ref)[c]
        assert refine.match(a, b, 0.010) >= 0.99 * len(b) and abs(len(a) - len(b)) <= 1
    for c, (m, port, copy) in doc["stock_parity"].items():
        assert m == port == copy, (c, m, port, copy)


def test_empty_output_or_checkpoint_variables_are_refused(tmp_path, monkeypatch):
    import adtof_corpus_job as J
    env = _job_env(tmp_path, 1)
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("SPARK_CHECKPOINT_DIR", "")
    with pytest.raises(SystemExit, match="must be set"):
        J.main([])


def test_job_state_records_terminal_outcomes_and_survives_pruning(tmp_path, monkeypatch):
    from scripts import adtof_corpus_submit as S  # puts blinky-server on the path
    from blinky_server.spark.client import NotFound
    monkeypatch.setattr(S, "LEDGER", tmp_path / "ledger.jsonl")

    class Fake:
        def __init__(self, states):
            self.states = states

        def job(self, jid):
            if self.states[jid] is None:
                raise NotFound(jid)
            return {"state": self.states[jid]}
    outcomes: dict[str, str] = {}
    assert S.job_state(Fake({"a": "succeeded"}), {"job_id": "a"}, outcomes) == "succeeded"
    assert [r["outcome"] for r in S.ledger()] == ["succeeded"]
    # pruned later: the recorded outcome answers; a job that ended unrecorded is unknown, not an error
    assert S.job_state(Fake({"a": None}), {"job_id": "a"}, outcomes) == "succeeded"
    assert S.job_state(Fake({"b": None}), {"job_id": "b"}, {}) == "unknown"
    assert S.job_state(Fake({"c": "running"}), {"job_id": "c"}, outcomes) == "running"
    assert len(S.ledger()) == 1  # a live state isn't recorded


def test_stripped_prefixes_give_back_the_clip_ids_and_their_stems(tmp_path, monkeypatch):
    """audio/0101 stages 010100.mp3 as 00.mp3 and stems/0101 stages 010100/drums.wav as 00/drums.wav."""
    import adtof_corpus_job as J
    a, s2 = tmp_path / "a", tmp_path / "s"
    (a).mkdir()
    (a / "00.mp3").write_bytes(b"x")
    (a / "57.mp3").write_bytes(b"x")
    for d in ("00", "57"):
        (s2 / d).mkdir(parents=True)
        (s2 / d / "drums.wav").write_bytes(b"x")
    rest = {"audio": "0101", "stems": "0101"}
    assert [i for i, _ in J.clips([("audio", a)], rest)] == ["010100", "010157"]
    idx = J.stem_index([("stems", s2)], rest)
    assert sorted(idx) == ["010100", "010157"] and idx["010157"] == s2 / "57" / "drums.wav"
